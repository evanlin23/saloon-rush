# Saloon Rush solver

Plans routes for the HackIllinois 2027 Saloon Rush challenge.

## Setup (once)

```bash
git clone https://github.com/evanlin23/saloon-rush
cd saloon-rush
python3 run.py setup
```

Needs Python 3.8+. Setup builds the fast C engine, which every tier then uses
automatically. If there is no C compiler, setup offers to install one (macOS:
Apple's Command Line Tools; Linux: `gcc` from your package manager), shows the
command and asks first. Add `--yes` to skip the question. On Windows, use WSL.
Without a compiler everything still works, just slower.

## Run

Download your world file from the challenge page into this folder, then run the
line for your tier:

```bash
python3 run.py tier1 world-tier-1.json
```

```bash
python3 run.py tier2 world-tier-2.json
```

```bash
python3 run.py tier3 world-tier-3.json
```

Each writes `plan-tier1.json`, `plan-tier2.json` or `plan-tier3.json`. Upload
that file on the challenge page. A new run only replaces it if it scores higher.

## Options

- Search longer: add `--minutes 30` (Tier 2 defaults to 2 minutes, Tier 3 to 5).
- Tier 3, continue from your best plan:
  `python3 run.py tier3 world-tier-3.json --from plan-tier3.json --minutes 60`

## Files

`run.py` runs the steps above. Under the hood: `solver.py` (Tier 1),
`solver2.py` and its C engine `lns.c` (Tiers 2–3), `add_cocktails.py` (Tier 3
power-ups) and `validate.py`, which checks and scores a plan independently.
World files and plans stay local (`.gitignore`).
