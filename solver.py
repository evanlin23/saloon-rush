#!/usr/bin/env python3
"""Saloon Rush solver: single-driver pickup-and-delivery with soft deadlines.

Usage: python3 solver.py world.json plan.json [--timing edge|path|safe]
                         [--restarts N] [--iters N] [--seed S] [--workers N]

The plan is built from a sequence of pickup/dropoff events. Simulated annealing
searches over which orders to serve and in what order; the objective is the
grader's score, then fewer travel minutes.

--timing picks how walking minutes are computed (see travel_tables):
  edge  the literal rule: each edge takes ceil(length / speed * congestion)
        minutes and the walk follows the fastest path (default).
  safe  for every pair of nodes, the largest time any reasonable reading of the
        rules could give. Arriving later than the fastest walk is always legal,
        so a 'safe' plan stays valid however the grader rounds or picks paths.
  path  fastest path with the whole path rounded up once (most optimistic).
"""
import argparse
import heapq
import json
import math
import os
import random
from multiprocessing import Pool

CLASSES = {"speedster": {"speed": 2, "capacity": 4}}
INF = float("inf")


def edge_minutes(e, speed):
    return math.ceil(e["length"] / speed * e["congestion"])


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


def travel_tables(world, speed):
    """Return minute tables dict[a][b] for three readings of the rules:
    'edge'  - fastest path, each edge rounded up (the literal rule text),
    'path'  - fastest path, whole path rounded up once,
    'safe'  - the max over 'edge', 'path' and shortest-by-length paths."""
    nodes = [n["id"] for n in world["nodes"]]
    adj = {n: [] for n in nodes}
    for e in world["edges"]:
        adj[e["a"]].append((e["b"], e))
        adj[e["b"]].append((e["a"], e))

    raw = lambda e: e["length"] / speed * e["congestion"]
    ceil_edge = lambda e: edge_minutes(e, speed)
    length = lambda e: e["length"]

    tables = {"edge": {}, "path": {}, "safe": {}}
    for s in nodes:
        a = dijkstra(adj, s, ceil_edge)                          # sum of per-edge ceils
        b = {k: math.ceil(v - 1e-9) for k, v in dijkstra(adj, s, raw).items()}  # ceil of path
        # Shortest-by-length paths: worst per-edge-ceil time among length-tied paths.
        dl = dijkstra(adj, s, length)
        order = sorted(dl, key=dl.get)
        worst = {s: 0}
        for u in order:
            for v, e in adj[u]:
                if abs(dl[u] + e["length"] - dl[v]) < 1e-9:
                    worst[v] = max(worst.get(v, 0), worst[u] + ceil_edge(e))
        tables["edge"][s] = dict(a)
        tables["path"][s] = dict(b)
        tables["safe"][s] = {t: max(a[t], b[t], worst[t]) for t in nodes}
    return tables


class Problem:
    """Events are ints: e = 2*order_index + kind (kind 0 = pickup, 1 = dropoff),
    so e ^ 1 is the partner event and e >> 1 the order index."""

    def __init__(self, world, driver, travel):
        self.world = world
        self.driver = driver
        cls = CLASSES[driver["class"]]
        self.cap = cls["capacity"]
        self.end = world["shift_end"]
        self.orders = world["orders"]
        self.n = len(self.orders)
        names = [n["id"] for n in world["nodes"]]
        ix = {v: k for k, v in enumerate(names)}
        self.names = names
        self.D = [[travel[a][b] for b in names] for a in names]
        self.start = ix[driver["start"]]
        self.enode, self.ready, self.deadline = [], [], []
        for o in self.orders:
            self.enode += [ix[o["target"]], ix[o["fence"]]]
            self.ready += [o["ready_at"], 0]
            self.deadline += [0, o["deadline"]]
        self.init_state = (0, self.start, 0, 0, 0)  # t, node, load, score, travel

    def sim(self, state, events):
        """Advance state through events; None if capacity or shift_end is broken."""
        t, node, load, score, travel = state
        D, enode, cap, end = self.D, self.enode, self.cap, self.end
        for e in events:
            nxt = enode[e]
            d = D[node][nxt]
            t += d
            travel += d
            node = nxt
            if e & 1:
                load -= 1
                if t > end:
                    return None
                late = t - self.deadline[e]
                score += 100 if late <= 0 else (100 - 5 * late if late < 16 else 20)
            else:
                r = self.ready[e]
                if t < r:
                    t = r
                load += 1
                if load > cap or t > end:
                    return None
        return (t, node, load, score, travel)

    def evaluate(self, seq):
        s = self.sim(self.init_state, seq)
        return None if s is None else (s[3], s[4])

    def to_commands(self, seq):
        cmds = []
        t = 0
        node = self.start
        for e in seq:
            o = self.orders[e >> 1]
            nxt = self.enode[e]
            if nxt != node:
                t += self.D[node][nxt]
                node = nxt
                cmds.append({"t": t, "cmd": "go", "to": self.names[nxt]})
            if e & 1:
                cmds.append({"t": t, "cmd": "dropoff", "order": o["id"]})
            else:
                t = max(t, o["ready_at"])
                cmds.append({"t": t, "cmd": "pickup", "order": o["id"]})
        return cmds


def key(res):
    # Higher score first, then fewer travel minutes.
    return res[0] * 10000 - res[1]


def best_insert(p, seq, i):
    """Best (result, new_seq) from inserting order i's pickup and dropoff, or None."""
    P, Dv = 2 * i, 2 * i + 1
    L = len(seq)
    prefix = [p.init_state]
    for e in seq:
        nxt = p.sim(prefix[-1], (e,)) if prefix[-1] is not None else None
        prefix.append(nxt)
    best, best_pos = None, None
    for a in range(L + 1):
        if prefix[a] is None:
            break
        cur = p.sim(prefix[a], (P,))
        for b in range(a, L + 1):
            if cur is None:
                break
            s = p.sim(cur, (Dv,))
            if s is not None:
                s = p.sim(s, seq[b:])
                if s is not None:
                    r = (s[3], s[4])
                    if best is None or key(r) > key(best):
                        best, best_pos = r, (a, b)
            if b < L:
                cur = p.sim(cur, (seq[b],))
    if best is None:
        return None
    a, b = best_pos
    return best, seq[:a] + [P] + seq[a:b] + [Dv] + seq[b:]


def greedy(p, rng):
    seq = []
    idx = list(range(p.n))
    rng.shuffle(idx)
    idx.sort(key=lambda i: p.orders[i]["ready_at"] + rng.random() * 10)
    for i in idx:
        b = best_insert(p, seq, i)
        if b is not None:
            seq = b[1]
    return seq


def ruin_recreate(p, rng, seq):
    served = sorted({e >> 1 for e in seq})
    if not served:
        return None
    k = min(len(served), rng.randint(2, 6))
    if rng.random() < 0.5:
        # related removal: orders whose ready times are close to a seed order
        s = rng.choice(served)
        served.sort(key=lambda i: abs(p.orders[i]["ready_at"] - p.orders[s]["ready_at"])
                    + rng.random() * 8)
        drop = set(served[:k])
    else:
        drop = set(rng.sample(served, k))
    seq = [e for e in seq if (e >> 1) not in drop]
    present = {e >> 1 for e in seq}
    todo = [i for i in range(p.n) if i not in present]
    rng.shuffle(todo)
    if rng.random() < 0.5:
        todo.sort(key=lambda i: p.orders[i]["deadline"])
    for i in todo:
        b = best_insert(p, seq, i)
        if b is not None:
            seq = b[1]
    return seq


def anneal(p, rng, iters, t0=40.0, t1=0.3):
    seq = greedy(p, rng)
    cur = p.evaluate(seq)
    best_seq, best = list(seq), cur
    for it in range(iters):
        T = t0 * (t1 / t0) ** (it / iters)
        m = rng.random()
        cand = None
        if m < 0.04:
            cand = ruin_recreate(p, rng, seq)
        elif m < 0.08:
            present = {e >> 1 for e in seq}
            unserved = [i for i in range(p.n) if i not in present]
            if unserved:
                b = best_insert(p, seq, rng.choice(unserved))
                if b is not None:
                    cand = b[1]
        elif m < 0.11 and seq:
            i = rng.choice(seq) >> 1
            cand = [e for e in seq if (e >> 1) != i]
        elif m < 0.25 and seq:
            # relocate one order's pickup and dropoff to random positions
            i = rng.choice(seq) >> 1
            base = [e for e in seq if (e >> 1) != i]
            a = rng.randint(0, len(base))
            s1 = base[:a] + [2 * i] + base[a:]
            c = rng.randint(a + 1, len(s1))
            cand = s1[:c] + [2 * i + 1] + s1[c:]
        elif m < 0.75 and len(seq) > 1:
            # move one event within the range allowed by its partner
            j = rng.randrange(len(seq))
            ev = seq[j]
            rest = seq[:j] + seq[j + 1:]
            partner = rest.index(ev ^ 1)
            if ev & 1 == 0:
                pos = rng.randint(0, partner)
            else:
                pos = rng.randint(partner + 1, len(rest))
            cand = rest[:pos] + [ev] + rest[pos:]
        elif len(seq) > 3:
            # reverse a short segment; reject if a dropoff now precedes its pickup
            a = rng.randrange(len(seq) - 1)
            b = rng.randint(a + 2, min(len(seq), a + 8))
            cand = seq[:a] + seq[a:b][::-1] + seq[b:]
            seen = set()
            for e in cand:
                if e & 1 and (e ^ 1) not in seen:
                    cand = None
                    break
                seen.add(e)
        if cand is None:
            continue
        r = p.evaluate(cand)
        if r is None:
            continue
        delta = key(r) - key(cur)
        if delta >= 0 or rng.random() < math.exp(delta / (T * 10000)):
            seq, cur = cand, r
            if key(cur) > key(best):
                best_seq, best = list(seq), cur
    return best_seq, best


def _run(job):
    world_path, timing, seed, iters = job
    world = json.load(open(world_path))
    driver = world["drivers"][0]
    travel = travel_tables(world, CLASSES[driver["class"]]["speed"])[timing]
    return anneal(Problem(world, driver, travel), random.Random(seed), iters)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("world")
    ap.add_argument("plan")
    ap.add_argument("--restarts", type=int, default=24)
    ap.add_argument("--iters", type=int, default=60000)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--timing", choices=["edge", "path", "safe"], default="edge")
    ap.add_argument("--workers", type=int, default=os.cpu_count())
    args = ap.parse_args()

    world = json.load(open(args.world))
    assert len(world["drivers"]) == 1, "this solver handles a single driver"
    driver = world["drivers"][0]
    speed = CLASSES[driver["class"]]["speed"]
    travel = travel_tables(world, speed)[args.timing]
    p = Problem(world, driver, travel)

    jobs = [(args.world, args.timing, args.seed * 1000 + r, args.iters)
            for r in range(args.restarts)]
    best_seq, best = None, None
    with Pool(args.workers) as pool:
        for r, (s, res) in enumerate(pool.imap(_run, jobs)):
            print(f"restart {r:2d}: score={res[0]} travel={res[1]} served={len(s)//2}",
                  flush=True)
            if best is None or key(res) > key(best):
                best_seq, best = s, res

    plan = {"instance": world["instance"],
            "routes": {driver["id"]: p.to_commands(best_seq)}}
    with open(args.plan, "w") as f:
        json.dump(plan, f, indent=2)
    print(f"BEST score={best[0]} travel={best[1]} served={len(best_seq)//2}/{p.n}")


if __name__ == "__main__":
    main()
