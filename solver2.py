#!/usr/bin/env python3
"""Saloon Rush multi-driver solver (Tier 2 and later).

Usage: python3 solver2.py world.json plan.json [--timing edge|path|safe]
                          [--seconds S] [--workers N] [--seed S]
                          [--coin-value L] [--stack] [--init plan.json] [--t0 T]
                          [--engine py|c] [--keep-all] [--workdir DIR] [--check]

Each order is served by at most one driver. Each driver's route is a sequence of
pickup/dropoff events, and it leaves each stop as soon as it can (arriving early
never hurts: it just waits). The search is large-neighbourhood search: remove a
handful of orders (random, related, or from one route), reinsert them and some
unserved orders at their best positions across all drivers, and accept the result
by simulated annealing on (score, then fewer travel minutes).

--timing picks how walking minutes are computed for each class:
  edge  the literal rule: each edge takes ceil(length / speed * congestion)
        minutes (congestion = 1 for classes that ignore it), fastest path (default).
  safe  the largest time any reasonable reading of the rules could give, so the
        plan stays valid however the grader rounds or picks paths.
  path  fastest path with the whole path rounded up once (most optimistic).
"""
import argparse
import contextlib
import heapq
import json
import math
import os
import random
import shutil
import subprocess
import tempfile
import time
from multiprocessing import Pool

CLASSES = {
    "speedster": {"speed": 2, "capacity": 4, "congestion": True, "forbid": set()},
    "disguiser": {"speed": 1, "capacity": 2, "congestion": False, "forbid": {"exposed"}},
    "hauler": {"speed": 1.5, "capacity": 8, "congestion": True, "forbid": {"narrow"}},
}
INF = 10 ** 9


def dijkstra(adj, src, weight):
    dist = {src: 0}
    pq = [(0, src)]
    while pq:
        d, u = heapq.heappop(pq)
        if d > dist[u]:
            continue
        for v, e in adj[u]:
            nd = d + weight(e)
            if nd < dist.get(v, INF):
                dist[v] = nd
                heapq.heappush(pq, (nd, v))
    return dist


def class_table(world, cls, sources, timing):
    """dict[src][dst] -> minutes for one class, over the edges it may use."""
    c = CLASSES[cls]
    adj = {n["id"]: [] for n in world["nodes"]}
    for e in world["edges"]:
        if set(e.get("tags", [])) & c["forbid"]:
            continue
        adj[e["a"]].append((e["b"], e))
        adj[e["b"]].append((e["a"], e))
    mult = (lambda e: e["congestion"]) if c["congestion"] else (lambda e: 1)
    raw = lambda e: e["length"] / c["speed"] * mult(e)
    ceil_edge = lambda e: math.ceil(raw(e) - 1e-9)
    out = {}
    for s in sources:
        a = dijkstra(adj, s, ceil_edge)
        if timing == "edge":
            out[s] = a
            continue
        b = {k: math.ceil(v - 1e-9) for k, v in dijkstra(adj, s, raw).items()}
        if timing == "path":
            out[s] = b
            continue
        dl = dijkstra(adj, s, lambda e: e["length"])
        worst = {s: 0}
        for u in sorted(dl, key=dl.get):
            for v, e in adj[u]:
                if abs(dl[u] + e["length"] - dl[v]) < 1e-9:
                    worst[v] = max(worst.get(v, 0), worst[u] + ceil_edge(e))
        out[s] = {t: max(a[t], b[t], worst[t]) for t in a}
    return out


class Problem:
    """Events are ints: e = 2*order_index + kind (0 pickup, 1 dropoff)."""

    def __init__(self, world, timing):
        self.world = world
        self.end = world["shift_end"]
        self.orders = world["orders"]
        self.n = len(self.orders)
        self.drivers = world["drivers"]
        key_nodes = sorted({d["start"] for d in self.drivers}
                           | {o["target"] for o in self.orders}
                           | {o["fence"] for o in self.orders})
        self.names = key_nodes
        ix = {v: k for k, v in enumerate(key_nodes)}
        self.mats = {}
        for cls in {d["class"] for d in self.drivers}:
            tab = class_table(world, cls, key_nodes, timing)
            self.mats[cls] = [[tab[a].get(b, INF) for b in key_nodes] for a in key_nodes]
        self.enode, self.ready, self.deadline = [], [], []
        for o in self.orders:
            self.enode += [ix[o["target"]], ix[o["fence"]]]
            self.ready += [o["ready_at"], 0]
            self.deadline += [0, o["deadline"]]
        self.start = [ix[d["start"]] for d in self.drivers]
        self.cap = [CLASSES[d["class"]]["capacity"] for d in self.drivers]
        self.D = [self.mats[d["class"]] for d in self.drivers]
        # relatedness metric between orders, using the speedster-like fastest table
        M = self.mats[self.drivers[0]["class"]]
        self.related = [[M[self.enode[2 * i]][self.enode[2 * j]]
                         + M[self.enode[2 * i + 1]][self.enode[2 * j + 1]]
                         + 0.5 * abs(self.orders[i]["ready_at"] - self.orders[j]["ready_at"])
                         for j in range(self.n)] for i in range(self.n)]


OFF = 1000
TABLE = None


def set_coin_value(lam, stack=False):
    """Per-delivery objective by lateness. lam = 0 gives the grader's points.
    lam > 0 (Tier 3) also values coins at lam points each, and treats a late
    delivery as if a cactus cocktail (+15 min, 150 coins) could save it; a saved
    delivery earns coins against its extended deadline. With stack, two cocktails
    (+30 min, 300 coins) are also considered. add_cocktails.py later decides
    which cocktails are actually affordable."""
    global TABLE

    def base(L):
        return 100 if L <= 0 else max(20, 100 - 5 * L)

    def coins(L):
        return 100 if L <= -10 else (50 if L <= 0 else 0)

    def eff(L):
        v = base(L) + lam * coins(L)
        if lam > 0 and L > 0:
            v = max(v, base(L - 15) + lam * (coins(L - 15) - 150))
            if stack:
                v = max(v, base(L - 30) + lam * (coins(L - 30) - 300))
        return v

    TABLE = [eff(L) for L in range(-OFF, OFF)]


set_coin_value(0)


def points(late):
    return TABLE[late + OFF]


class Route:
    __slots__ = ("p", "d", "seq", "T", "N", "LD", "SC", "TR", "D", "cap")

    def __init__(self, p, d, seq=None):
        self.p, self.d = p, d
        self.D, self.cap = p.D[d], p.cap[d]
        self.seq = list(seq or [])
        self.rebuild()

    def rebuild(self):
        """Prefix states: index j = state before seq[j]. Returns False if infeasible."""
        p = self.p
        t, node, load, sc, tr = 0, p.start[self.d], 0, 0, 0
        T, N, LD, SC, TR = [t], [node], [load], [sc], [tr]
        ok = True
        for e in self.seq:
            nn = p.enode[e]
            dd = self.D[node][nn]
            t += dd
            tr += dd
            node = nn
            if e & 1:
                load -= 1
                sc += points(t - p.deadline[e])
            else:
                if t < p.ready[e]:
                    t = p.ready[e]
                load += 1
                if load > self.cap:
                    ok = False
            if t > p.end:
                ok = False
            T.append(t); N.append(node); LD.append(load); SC.append(sc); TR.append(tr)
        self.T, self.N, self.LD, self.SC, self.TR = T, N, LD, SC, TR
        return ok

    @property
    def score(self):
        return self.SC[-1]

    @property
    def travel(self):
        return self.TR[-1]

    def best_insert(self, i):
        """Best (key_delta, dscore, dtravel, a, b) for inserting order i, or None.
        Pickup goes before seq[a], dropoff before seq[b] (a <= b)."""
        p = self.p
        seq, L = self.seq, len(self.seq)
        T, N, LD, SC, TR = self.T, self.N, self.LD, self.SC, self.TR
        D, cap, end = self.D, self.cap, p.end
        enode, ready, dl = p.enode, p.ready, p.deadline
        P = 2 * i
        pn, qn, rp, dq = enode[P], enode[P + 1], ready[P], dl[P + 1]
        base_sc, base_tr = SC[L], TR[L]
        best = None
        for a in range(L + 1):
            if LD[a] + 1 > cap:
                continue
            d0 = D[N[a]][pn]
            t = T[a] + d0
            if t < rp:
                t = rp
            if t > end:
                continue
            tr, sc, node, load = TR[a] + d0, SC[a], pn, LD[a] + 1
            b = a
            while True:
                d2 = D[node][qn]
                t2 = t + d2
                if t2 <= end:
                    tr2 = tr + d2
                    sc2 = sc + points(t2 - dq)
                    n2 = qn
                    j = b
                    ok = True
                    while j < L:
                        e = seq[j]
                        nn = enode[e]
                        dd = D[n2][nn]
                        t2 += dd
                        tr2 += dd
                        n2 = nn
                        if e & 1:
                            lt = t2 - dl[e]
                            sc2 += TABLE[lt + OFF]
                        elif t2 < ready[e]:
                            t2 = ready[e]
                        if t2 > end:
                            ok = False
                            break
                        j += 1
                        if t2 == T[j]:
                            sc2 += SC[L] - SC[j]
                            tr2 += TR[L] - TR[j]
                            break
                    if ok:
                        ds, dt = sc2 - base_sc, tr2 - base_tr
                        k = ds * 10000 - dt
                        if best is None or k > best[0]:
                            best = (k, ds, dt, a, b)
                if b == L:
                    break
                e = seq[b]
                nn = enode[e]
                dd = D[node][nn]
                t += dd
                tr += dd
                node = nn
                if e & 1:
                    load -= 1
                    sc += points(t - dl[e])
                else:
                    if t < ready[e]:
                        t = ready[e]
                    load += 1
                    if load > cap:
                        break
                if t > end:
                    break
                b += 1
        return best

    def insert(self, i, a, b):
        P = 2 * i
        s = self.seq
        self.seq = s[:a] + [P] + s[a:b] + [P + 1] + s[b:]
        self.rebuild()

    def remove(self, orders):
        self.seq = [e for e in self.seq if (e >> 1) not in orders]
        self.rebuild()

    def commands(self):
        p = self.p
        cmds, t, node = [], 0, p.start[self.d]
        for e in self.seq:
            o = p.orders[e >> 1]
            nn = p.enode[e]
            if nn != node:
                t += self.D[node][nn]
                node = nn
                cmds.append({"t": t, "cmd": "go", "to": p.names[nn]})
            if e & 1:
                cmds.append({"t": t, "cmd": "dropoff", "order": o["id"]})
            else:
                t = max(t, o["ready_at"])
                cmds.append({"t": t, "cmd": "pickup", "order": o["id"]})
        return cmds


class Solution:
    def __init__(self, p):
        self.p = p
        self.routes = [Route(p, d) for d in range(len(p.drivers))]
        self.where = {}  # order -> driver

    def total(self):
        sc = sum(r.score for r in self.routes)
        tr = sum(r.travel for r in self.routes)
        return sc, tr

    def key(self):
        sc, tr = self.total()
        return sc * 10000 - tr

    def try_insert(self, i, rng=None, noise=0.0):
        best, bd = None, None
        for d, r in enumerate(self.routes):
            b = r.best_insert(i)
            if b is None:
                continue
            k = b[0] + (rng.random() * noise * 10000 if noise else 0)
            if best is None or k > best[0]:
                best, bd = (k,) + b[1:], d
        if best is None or best[1] * 10000 - best[2] <= 0:
            return False
        self.routes[bd].insert(i, best[3], best[4])
        self.where[i] = bd
        return True

    def remove(self, orders):
        by = {}
        for i in orders:
            by.setdefault(self.where.pop(i), set()).add(i)
        for d, s in by.items():
            self.routes[d].remove(s)

    def snapshot(self):
        return [list(r.seq) for r in self.routes], dict(self.where)

    def restore(self, snap):
        seqs, where = snap
        for r, s in zip(self.routes, seqs):
            if r.seq != s:
                r.seq = list(s)
                r.rebuild()
        self.where = dict(where)


def construct(p, rng):
    sol = Solution(p)
    idx = list(range(p.n))
    rng.shuffle(idx)
    idx.sort(key=lambda i: p.orders[i]["deadline"] + rng.random() * 20)
    for i in idx:
        sol.try_insert(i)
    return sol


def seqs_from_plan(p, plan):
    """Event sequences for each driver from an existing plan's pickups/dropoffs."""
    idx = {o["id"]: i for i, o in enumerate(p.orders)}
    out = []
    for d in p.drivers:
        seq = []
        for c in plan["routes"].get(d["id"], []):
            if c["cmd"] == "pickup":
                seq.append(2 * idx[c["order"]])
            elif c["cmd"] == "dropoff":
                seq.append(2 * idx[c["order"]] + 1)
        out.append(seq)
    return out


def lns(p, seed, seconds, t0=25.0, t1=0.5, init=None):
    rng = random.Random(seed)
    if init:
        sol = Solution(p)
        for d, s in enumerate(init):
            sol.routes[d].seq = list(s)
            assert sol.routes[d].rebuild(), "warm-start plan is infeasible under this timing"
            for e in s:
                sol.where[e >> 1] = d
    else:
        sol = construct(p, rng)
    cur = sol.key()
    best_snap, best = sol.snapshot(), cur
    start = time.time()
    it = 0
    while True:
        el = time.time() - start
        if el > seconds:
            break
        T = t0 * (t1 / t0) ** (el / seconds)
        it += 1
        snap = sol.snapshot()
        assigned = list(sol.where)
        unassigned = [i for i in range(p.n) if i not in sol.where]
        k = rng.randint(3, 12)
        m = rng.random()
        if m < 0.4 and assigned:
            s = rng.choice(assigned)
            rel = p.related[s]
            drop = sorted(assigned, key=lambda i: rel[i] + rng.random() * 6)[:k]
        elif m < 0.6:
            d = rng.randrange(len(sol.routes))
            mine = [i for i in assigned if sol.where[i] == d]
            drop = rng.sample(mine, min(len(mine), k)) if mine else []
        else:
            drop = rng.sample(assigned, min(k, len(assigned)))
        sol.remove(set(drop))
        cands = drop + rng.sample(unassigned, min(len(unassigned), rng.randint(0, 2 * k)))
        rng.shuffle(cands)
        r = rng.random()
        if r < 0.3:
            cands.sort(key=lambda i: p.orders[i]["deadline"])
        elif r < 0.5:
            cands.sort(key=lambda i: p.orders[i]["ready_at"])
        noise = 3.0 if rng.random() < 0.3 else 0.0
        for i in cands:
            sol.try_insert(i, rng, noise)
        new = sol.key()
        delta = (new - cur) / 10000
        if delta >= 0 or rng.random() < math.exp(delta / T):
            cur = new
            if cur > best:
                best, best_snap = cur, sol.snapshot()
        else:
            sol.restore(snap)
    sol.restore(best_snap)
    return sol.snapshot()[0], sol.total(), it


def _run(job):
    world_path, timing, seed, seconds, lam, stack, t0, init = job
    set_coin_value(lam, stack)
    p = Problem(json.load(open(world_path)), timing)
    return lns(p, seed, seconds, t0=t0, init=init)


def find_compiler():
    """$CC if set, else the first of gcc, clang, cc on PATH (None if none)."""
    cc = os.environ.get("CC")
    if cc:
        return shutil.which(cc) or cc
    return shutil.which("gcc") or shutil.which("clang") or shutil.which("cc")


def build_engine():
    """Compile lns.c next to this file if needed; return the executable's path."""
    here = os.path.dirname(os.path.abspath(__file__))
    src = os.path.join(here, "lns.c")
    exe = os.path.join(here, "lns.exe" if os.name == "nt" else "lns")
    if not os.path.exists(exe) or os.path.getmtime(exe) < os.path.getmtime(src):
        cc = find_compiler()
        if not cc:
            raise OSError("no C compiler found (gcc, clang or cc)")
        r = subprocess.run([cc, "-O2", "-march=native", "-o", exe, src, "-lm"],
                           capture_output=True, text=True)
        if r.returncode != 0:  # e.g. Apple clang on arm64 rejects -march=native
            subprocess.run([cc, "-O2", "-o", exe, src, "-lm"], check=True)
    return exe


def run_c(p, init, args):
    """Run the C search core (lns.c), one process per worker. Returns results in
    the same shape as _run: [(seqs, (objective, travel), iterations), ...]."""
    exe = build_engine()
    classes = sorted(p.mats)
    if args.workdir:
        os.makedirs(args.workdir, exist_ok=True)
    ctx = contextlib.nullcontext(args.workdir) if args.workdir else tempfile.TemporaryDirectory()
    with ctx as tmp:
        data = os.path.join(tmp, "data.txt")
        with open(data, "w") as f:
            K = len(p.names)
            f.write(f"{p.n} {len(p.drivers)} {K} {p.end} {len(classes)}\n")
            for d, drv in enumerate(p.drivers):
                f.write(f"{p.cap[d]} {p.start[d]} {classes.index(drv['class'])}\n")
            for c in classes:
                for row in p.mats[c]:
                    f.write(" ".join(str(min(x, 10 ** 8)) for x in row) + "\n")
            for i, o in enumerate(p.orders):
                f.write(f"{p.enode[2 * i]} {p.enode[2 * i + 1]} {o['ready_at']} {o['deadline']}\n")
            f.write(f"{OFF} {len(TABLE)}\n" + " ".join(repr(float(x)) for x in TABLE) + "\n")
            f.write("1\n" if init else "0\n")
            for s in init or []:
                f.write(" ".join(str(x) for x in [len(s)] + list(s)) + "\n")
        procs, outs = [], []
        for w in range(args.workers):
            out = os.path.join(tmp, f"out{w}.txt")
            cmd = [exe, data, out, str(args.seed * 1000 + w), str(args.seconds),
                   str(args.t0), "0.5"] + (["--check"] if args.check else [])
            procs.append(subprocess.Popen(cmd))
            outs.append(out)
        for pr in procs:
            if pr.wait() != 0:
                raise SystemExit("lns worker failed")
        results = []
        for out in outs:
            with open(out) as f:
                obj, tr, it = f.readline().split()
                seqs = []
                for _ in p.drivers:
                    row = [int(x) for x in f.readline().split()]
                    seqs.append(row[1:1 + row[0]])
            results.append((seqs, (float(obj), int(tr)), int(it)))
    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("world")
    ap.add_argument("plan")
    ap.add_argument("--timing", choices=["edge", "path", "safe"], default="edge")
    ap.add_argument("--seconds", type=float, default=120)
    ap.add_argument("--workers", type=int, default=os.cpu_count())
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--coin-value", type=float, default=0.0,
                    help="Tier 3: points per coin; >0 plans for cactus cocktails")
    ap.add_argument("--init", help="warm-start from this plan.json")
    ap.add_argument("--t0", type=float, default=25.0,
                    help="starting annealing temperature (lower it for warm starts)")
    ap.add_argument("--stack", action="store_true",
                    help="Tier 3: plan for up to two cocktails on one order")
    ap.add_argument("--engine", choices=["py", "c"], default="py",
                    help="c: run the search in lns.c (much faster; needs gcc or clang)")
    ap.add_argument("--workdir", help="with --engine c: keep worker files here; each "
                    "worker's best so far is in out<N>.txt, rewritten at most every 10 s")
    ap.add_argument("--keep-all", action="store_true",
                    help="also write each worker's plan as <plan>.w<N>.json")
    ap.add_argument("--check", action="store_true",
                    help="with --engine c: verify every insertion against a rebuild")
    args = ap.parse_args()

    world = json.load(open(args.world))
    set_coin_value(args.coin_value, args.stack)
    p = Problem(world, args.timing)
    init = seqs_from_plan(p, json.load(open(args.init))) if args.init else None
    if args.engine == "c":
        results = run_c(p, init, args)
    else:
        jobs = [(args.world, args.timing, args.seed * 1000 + w, args.seconds, args.coin_value,
                 args.stack, args.t0, init)
                for w in range(args.workers)]
        with Pool(args.workers) as pool:
            results = pool.map(_run, jobs)
    for w, (_, (sc, tr), it) in enumerate(results):
        print(f"worker {w}: score={sc} travel={tr} iterations={it}")
    if args.keep_all:
        stem = args.plan[:-5] if args.plan.endswith(".json") else args.plan
        for w, (ws, _, _) in enumerate(results):
            wr = {p.drivers[d]["id"]: Route(p, d, s).commands() for d, s in enumerate(ws)}
            with open(f"{stem}.w{w}.json", "w") as f:
                json.dump({"instance": world["instance"], "routes": wr}, f, indent=1)
    seqs, (sc, tr), _ = max(results, key=lambda r: (r[1][0], -r[1][1]))

    routes = {}
    served = 0
    for d, s in enumerate(seqs):
        r = Route(p, d, s)
        assert r.rebuild(), "internal error: infeasible route"
        routes[p.drivers[d]["id"]] = r.commands()
        served += len(s) // 2
        print(f"  {p.drivers[d]['id']:12s} orders={len(s)//2:3d} score={r.score:7.0f} travel={r.travel}")
    total_sc = sum(Route(p, d, s).score for d, s in enumerate(seqs))
    total_tr = sum(Route(p, d, s).travel for d, s in enumerate(seqs))
    assert abs(total_sc - sc) < 1e-6 and total_tr == tr, \
        f"engine and Python disagree: {sc},{tr} vs {total_sc},{total_tr}"
    plan = {"instance": world["instance"], "routes": routes}
    with open(args.plan, "w") as f:
        json.dump(plan, f, indent=1)
    label = "objective" if args.coin_value else "score"
    print(f"BEST {label}={sc} travel={tr} served={served}/{p.n}")


if __name__ == "__main__":
    main()
