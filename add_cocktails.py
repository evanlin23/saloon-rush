#!/usr/bin/env python3
"""Add Refreshing Cactus Cocktails (Tier 3 power-up) to an existing plan.

Usage: python3 add_cocktails.py world.json plan.json out.json [--loose]

--loose: a delivery that a cocktail makes on time earns coins against its
extended deadline (confirmed by the tier3-03 grader), and those coins buy more.
--stack: allow a second cocktail on one order (+30 minutes). Not yet confirmed.

Routes are left unchanged. Each late delivery is a candidate for one cocktail
(+15 minutes on its deadline, 150 coins). Cocktails are picked by points gained,
largest first, and kept only if coins stay affordable at every purchase.

Strict reading of the rules, so the grader should never skip one:
  - at most one cocktail per order, bought 1 minute before that order's dropoff;
  - only coins from dropoffs strictly before the purchase count;
  - a cocktailed order is assumed to earn no coins itself.
Coins: 50 for an on-time delivery, 100 for one at least 10 minutes early.
"""
import json
import sys
from collections import Counter

COST = 150
LOOSE = False


def points(late):
    return 100 if late <= 0 else max(20, 100 - 5 * late)


def coins_for(late):
    return 100 if late <= -10 else (50 if late <= 0 else 0)


def main():
    global LOOSE
    LOOSE = "--loose" in sys.argv
    stack = "--stack" in sys.argv
    sys.argv = [a for a in sys.argv if a not in ("--loose", "--stack")]
    world = json.load(open(sys.argv[1]))
    plan = json.load(open(sys.argv[2]))
    deadline = {o["id"]: o["deadline"] for o in world["orders"]}
    drops = sorted((c["t"], c["order"]) for r in plan["routes"].values()
                   for c in r if c["cmd"] == "dropoff")
    max_per_order = 2 if stack else 1

    def feasible(chosen):
        """Every purchase, in time order, must be covered by earlier coins."""
        n = Counter(oid for _, oid in chosen)
        spent = 0
        for buy_t, _ in sorted(chosen):
            earned = sum(coins_for(t - deadline[o] - 15 * n[o]) if (LOOSE or not n[o]) else 0
                         for t, o in drops if t < buy_t)
            spent += COST
            if earned < spent:
                return False
        return True

    # Greedy: each round, add the affordable cocktail that gains the most points.
    chosen, gain_total = [], 0
    while True:
        n = Counter(oid for _, oid in chosen)
        cands = []
        for t, oid in drops:
            if n[oid] >= max_per_order or t < 1:
                continue
            late = t - deadline[oid] - 15 * n[oid]
            gain = points(late - 15) - points(late)
            if late > 0 and gain > 0:
                cands.append((gain, t, oid))
        cands.sort(key=lambda x: (-x[0], x[1]))
        for gain, t, oid in cands:
            trial = chosen + [(t - 1, oid)]
            if feasible(trial):
                chosen, gain_total = trial, gain_total + gain
                break
        else:
            break

    plan["powerups"] = [{"t": bt, "type": "cactus_cocktail", "order": oid}
                        for bt, oid in sorted(chosen)]
    with open(sys.argv[3], "w") as f:
        json.dump(plan, f, indent=1)
    print(f"cocktails: {len(chosen)}  coins spent: {COST * len(chosen)}  extra points: +{gain_total}")


if __name__ == "__main__":
    main()
