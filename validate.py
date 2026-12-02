#!/usr/bin/env python3
"""Replay a plan.json the way the Saloon Rush grader describes, and score it.

Usage: python3 validate.py world.json plan.json

Shortest paths are computed here independently of the solvers (Dijkstra over
each class's allowed edges), under each reading of the walking rule:
  edge    fastest path, each edge = ceil(length / speed * congestion)
  path    fastest path, the whole path rounded up once
  length  shortest path by length (worst tie), each edge rounded up
Classes that ignore congestion use a multiplier of 1. A plan valid under all
three readings is safe however the grader computes walks.
"""
import heapq
import json
import math
import sys

CLASSES = {
    "speedster": {"speed": 2, "capacity": 4, "congestion": True, "forbid": set()},
    "disguiser": {"speed": 1, "capacity": 2, "congestion": False, "forbid": {"exposed"}},
    "hauler": {"speed": 1.5, "capacity": 8, "congestion": True, "forbid": {"narrow"}},
}
INF = float("inf")


def dijkstra(adj, src, w):
    dist = {src: 0}
    pq = [(0, src)]
    while pq:
        d, u = heapq.heappop(pq)
        if d > dist[u]:
            continue
        for v, e in adj[u]:
            nd = d + w(e)
            if nd < dist.get(v, INF):
                dist[v] = nd
                heapq.heappush(pq, (nd, v))
    return dist


class Walks:
    """walks[mode][a][b] in minutes for one class; rows computed on demand."""

    def __init__(self, world, cls):
        c = CLASSES[cls]
        self.nodes = [n["id"] for n in world["nodes"]]
        self.adj = {n: [] for n in self.nodes}
        for e in world["edges"]:
            if set(e.get("tags", [])) & c["forbid"]:
                continue
            self.adj[e["a"]].append((e["b"], e))
            self.adj[e["b"]].append((e["a"], e))
        mult = (lambda e: e["congestion"]) if c["congestion"] else (lambda e: 1)
        self.raw = lambda e: e["length"] / c["speed"] * mult(e)
        self.ce = lambda e: math.ceil(self.raw(e) - 1e-9)
        self.rows = {}

    def row(self, s):
        if s not in self.rows:
            edge = dijkstra(self.adj, s, self.ce)
            path = {k: math.ceil(v - 1e-9) for k, v in dijkstra(self.adj, s, self.raw).items()}
            ln = dijkstra(self.adj, s, lambda e: e["length"])
            worst = {s: 0}
            for u in sorted(ln, key=ln.get):
                for v, e in self.adj[u]:
                    if abs(ln[u] + e["length"] - ln[v]) < 1e-9:
                        worst[v] = max(worst.get(v, 0), worst[u] + self.ce(e))
            self.rows[s] = {"edge": edge, "path": path, "length": worst}
        return self.rows[s]

    def get(self, mode, a, b):
        return self.row(a)[mode].get(b, INF)


def replay(world, plan, walks, mode):
    """walks[class] is a Walks object. Returns dict with score, travel, delivered, errors."""
    if plan.get("instance") != world["instance"]:
        return {"rejected": "instance mismatch"}
    drivers = {d["id"]: d for d in world["drivers"]}
    orders = {o["id"]: o for o in world["orders"]}
    nodes = {n["id"] for n in world["nodes"]}
    for did, route in plan["routes"].items():
        if did not in drivers:
            return {"rejected": f"unknown driver {did}"}
        for c in route:
            if c.get("cmd") == "go" and c.get("to") not in nodes:
                return {"rejected": f"unknown node {c.get('to')}"}
            if c.get("cmd") in ("pickup", "dropoff") and c.get("order") not in orders:
                return {"rejected": f"unknown order {c.get('order')}"}

    # Merge all commands in time order (stable within each route).
    events = []
    for di, (did, route) in enumerate(plan["routes"].items()):
        for idx, c in enumerate(route):
            t = c.get("t")
            events.append((t if isinstance(t, (int, float)) else -1, di, idx, did, c))
    events.sort(key=lambda x: (x[0], x[1], x[2]))

    state = {did: {"node": drivers[did]["start"], "prev": 0, "bag": set(), "dead": False}
             for did in plan["routes"]}
    lifted, done = set(), {}
    travel = 0
    errors = []
    for _, _, idx, did, c in events:
        s = state[did]
        if s["dead"]:
            continue
        cls = drivers[did]["class"]
        cap = CLASSES[cls]["capacity"]
        t = c.get("t")
        err = None
        if not isinstance(t, int) or isinstance(t, bool):
            err = "t is not a whole minute"
        elif t < s["prev"]:
            err = f"t={t} earlier than previous t={s['prev']}"
        elif t > world["shift_end"]:
            err = f"t={t} after shift_end"
        elif c["cmd"] == "go":
            need = walks[cls].get(mode, s["node"], c["to"])
            if t < s["prev"] + need:
                err = f"go {s['node']}->{c['to']} needs {need} min, has {t - s['prev']}"
            else:
                travel += need
                s["node"] = c["to"]
        elif c["cmd"] == "pickup":
            o = orders[c["order"]]
            if s["node"] != o["target"]:
                err = f"pickup {o['id']} at {s['node']}, table is {o['target']}"
            elif t < o["ready_at"]:
                err = f"pickup {o['id']} at t={t} before ready_at={o['ready_at']}"
            elif o["id"] in lifted:
                err = f"{o['id']} already lifted"
            elif len(s["bag"]) >= cap:
                err = "satchel full"
            else:
                lifted.add(o["id"])
                s["bag"].add(o["id"])
        elif c["cmd"] == "dropoff":
            o = orders[c["order"]]
            if s["node"] != o["fence"]:
                err = f"dropoff {o['id']} at {s['node']}, back room is {o['fence']}"
            elif o["id"] not in s["bag"]:
                err = f"not carrying {o['id']}"
            else:
                s["bag"].discard(o["id"])
                done[o["id"]] = t
        else:
            err = f"unknown cmd {c.get('cmd')}"
        if err:
            errors.append(f"{did}[{idx}]: {err}")
            s["dead"] = True
            continue
        s["prev"] = t

    extra, pu_log = apply_powerups(world, plan, done)
    score = 0
    late = {}
    for oid, t in done.items():
        mins = max(0, t - orders[oid]["deadline"] - extra.get(oid, 0))
        if mins:
            late[oid] = mins
        score += max(20, 100 - 5 * mins)
    return {"score": score, "travel": travel, "delivered": len(done),
            "late": late, "errors": errors, "powerups": pu_log}


STACK = False  # --stack: up to two cocktails on one order (+30 min)
LOOSE = False  # --loose: cocktail-saved deliveries earn coins vs the extended deadline
COSTS = {"big_belly_burger": 300, "cactus_cocktail": 150, "extra_satchel": 400}


def apply_powerups(world, plan, done):
    """Replay the powerups array under the strictest reading of the Tier 3 rules:
    a purchase at t is paid only from coins of dropoffs strictly before t; a
    cocktail counts only if bought strictly before that order's dropoff; a
    cocktailed order earns no coins. Returns ({order: extra_minutes}, log)."""
    pus = plan.get("powerups") or []
    if not pus:
        return {}, None
    orders = {o["id"]: o for o in world["orders"]}
    drivers = {d["id"] for d in world["drivers"]}
    cocktailed = {p.get("order") for p in pus if p.get("type") == "cactus_cocktail"}
    drops = sorted((t, oid) for oid, t in done.items())

    def coins(t, oid):
        if oid in cocktailed and not LOOSE:
            return 0
        late = t - orders[oid]["deadline"] - extra.get(oid, 0)
        return 100 if late <= -10 else (50 if late <= 0 else 0)

    extra, spent, applied, skipped = {}, 0, 0, []
    for p in sorted(pus, key=lambda p: p.get("t", -1)):
        t, typ = p.get("t"), p.get("type")
        why = None
        if not isinstance(t, int) or not 0 <= t <= world["shift_end"]:
            why = "bad t"
        elif typ not in COSTS:
            why = f"unknown type {typ}"
        elif typ == "cactus_cocktail" and p.get("order") not in orders:
            why = "unknown order"
        elif typ != "cactus_cocktail" and p.get("driver") not in drivers:
            why = "unknown driver"
        elif typ != "cactus_cocktail":
            why = "burger/satchel effects are not modelled by this checker"
        else:
            earned = sum(coins(dt, o) for dt, o in drops if dt < t)
            if earned - spent < COSTS[typ]:
                why = f"unaffordable ({earned - spent} coins left)"
            elif p["order"] in extra and not (STACK and extra[p["order"]] < 30):
                why = "another cocktail on one order (stacking not assumed)"
            elif p["order"] in done and done[p["order"]] <= t:
                why = "bought at/after the dropoff"
        if why:
            skipped.append(f"t={t} {typ} {p.get('order') or p.get('driver')}: {why}")
            continue
        spent += COSTS[typ]
        applied += 1
        extra[p["order"]] = extra.get(p["order"], 0) + 15
    return extra, {"applied": applied, "spent": spent, "skipped": skipped}


def main():
    global LOOSE, STACK
    LOOSE = "--loose" in sys.argv
    STACK = "--stack" in sys.argv
    world = json.load(open(sys.argv[1]))
    plan = json.load(open(sys.argv[2]))
    verbose = "-v" in sys.argv
    walks = {cls: Walks(world, cls) for cls in {d["class"] for d in world["drivers"]}}
    for mode in ("edge", "path", "length"):
        r = replay(world, plan, walks, mode)
        if "rejected" in r:
            print(f"{mode:6s}: REJECTED ({r['rejected']})")
            continue
        status = "VALID" if not r["errors"] else "INVALID " + "; ".join(r["errors"][:5])
        print(f"{mode:6s}: {status} | score={r['score']} delivered={r['delivered']}/"
              f"{len(world['orders'])} late={len(r['late'])} travel={r['travel']}")
        if r["powerups"]:
            pu = r["powerups"]
            print(f"        power-ups: {pu['applied']} applied, {pu['spent']} coins spent, "
                  f"{len(pu['skipped'])} skipped {pu['skipped'][:3]}")
        if verbose:
            print(f"        late minutes: {r['late']}")


if __name__ == "__main__":
    main()
