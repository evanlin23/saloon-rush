#!/usr/bin/env python3
"""One command per step for the Saloon Rush solver.

  python3 run.py setup [--yes]
  python3 run.py tier1 world-tier-1.json
  python3 run.py tier2 world-tier-2.json [--minutes N]
  python3 run.py tier3 world-tier-3.json [--minutes N] [--from plan-tier3.json]

Each tier writes plan-tierN.json in the current folder, checked with
validate.py. An existing plan-tierN.json for the same floor plan is only
replaced by a better one, so the file always holds your best plan.
"""
import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
PY = sys.executable


def script(name):
    return os.path.join(HERE, name)


def run(cmd):
    print("+", " ".join(["python3" if c == PY else os.path.relpath(c) if c.startswith(HERE) else c
                         for c in cmd]), flush=True)
    subprocess.run(cmd, check=True)


def engine(quiet=False):
    """'c' if the fast engine compiles here, else 'py'."""
    import solver2
    try:
        solver2.build_engine()
        return "c"
    except (OSError, subprocess.CalledProcessError) as e:
        if not quiet:
            print(f"note: could not compile the C engine ({e}); using the slower Python engine."
                  f" Run: python3 run.py setup")
        return "py"


def install_commands():
    """Commands that install a C compiler on this system, or None if unknown."""
    system = platform.system()
    if system == "Darwin":
        return [["xcode-select", "--install"]]
    if system != "Linux":
        return None
    root = hasattr(os, "geteuid") and os.geteuid() == 0
    sudo = [] if root else (["sudo"] if shutil.which("sudo") else None)
    if sudo is None:
        return None
    if shutil.which("apt-get"):
        return [sudo + ["apt-get", "update"], sudo + ["apt-get", "install", "-y", "gcc"]]
    for pm, cmd in [("dnf", ["dnf", "install", "-y", "gcc"]),
                    ("yum", ["yum", "install", "-y", "gcc"]),
                    ("pacman", ["pacman", "-S", "--noconfirm", "gcc"]),
                    ("zypper", ["zypper", "install", "-y", "gcc"]),
                    ("apk", ["apk", "add", "gcc", "musl-dev"])]:
        if shutil.which(pm):
            return [sudo + cmd]
    return None


def setup(assume_yes):
    if sys.version_info < (3, 8):
        sys.exit("Python 3.8 or newer is needed.")
    import solver2
    if not solver2.find_compiler():
        cmds = install_commands()
        if cmds is None:
            if platform.system() == "Windows":
                print("No C compiler found. On Windows, run this project inside WSL "
                      "(https://learn.microsoft.com/windows/wsl/install) and run setup there.")
            else:
                print("No C compiler found, and I don't know how to install one here. "
                      "Install gcc or clang, then run: python3 run.py setup")
        else:
            shown = " && ".join(" ".join(c) for c in cmds)
            print(f"No C compiler found. The fast engine needs one. This installs it:\n  {shown}")
            if assume_yes or (sys.stdin.isatty() and
                              input("Install it now? [Y/n] ").strip().lower() in ("", "y", "yes")):
                for c in cmds:
                    if subprocess.run(c).returncode != 0:
                        print("The install command failed.")
                        break
                if platform.system() == "Darwin":
                    print("Finish the installer window that opened, then run: python3 run.py setup")
                    return
            else:
                print("Skipped. Run that command yourself, then: python3 run.py setup")
    ok = engine(quiet=True) == "c"
    print("Setup done." + (" Fast C engine ready." if ok else
                           " No C engine, so runs use the slower Python engine."))


def check(world, plan_path, coins):
    """Score a plan with validate.py; stop if it is invalid."""
    import validate
    validate.LOOSE = validate.STACK = coins  # Tier 3 cocktail rules confirmed by the grader
    plan = json.load(open(plan_path))
    if plan.get("instance") != world["instance"]:
        return None
    walks = {c: validate.Walks(world, c) for c in {d["class"] for d in world["drivers"]}}
    r = validate.replay(world, plan, walks, "edge")
    if "rejected" in r or r["errors"]:
        sys.exit(f"{plan_path} failed the check: {r.get('rejected') or r['errors'][:3]}")
    return r


def keep_best(world, candidate, out, coins):
    new = check(world, candidate, coins)
    old = check(world, out, coins) if os.path.exists(out) else None
    if old and old["score"] > new["score"]:
        print(f"\nThis run scored {new['score']}; keeping your existing {out} ({old['score']}).")
        return
    shutil.copy(candidate, out)
    print(f"\n{out}: {new['score']} points, {new['delivered']}/{len(world['orders'])} delivered"
          f" ({len(new['late'])} late). Upload it on the challenge page.")


def main():
    ap = argparse.ArgumentParser(description="Saloon Rush: one command per step.")
    ap.add_argument("step", choices=["setup", "tier1", "tier2", "tier3"])
    ap.add_argument("world", nargs="?", help="world-tierN.json from the challenge page")
    ap.add_argument("--minutes", type=float, help="search time (tier2 default 2, tier3 default 5)")
    ap.add_argument("--from", dest="start", help="tier3: continue from this plan")
    ap.add_argument("--yes", action="store_true", help="setup: install a C compiler without asking")
    args = ap.parse_args()

    if args.step == "setup":
        setup(args.yes)
        return
    if not args.world:
        ap.error(f"{args.step} needs the world file, e.g. python3 run.py {args.step} "
                 f"world-{args.step[:4]}-{args.step[4]}.json")
    world = json.load(open(args.world))
    os.makedirs("runs", exist_ok=True)

    if args.step == "tier1":
        tmp = os.path.join("runs", "tier1.json")
        run([PY, script("solver.py"), args.world, tmp])
        keep_best(world, tmp, "plan-tier1.json", coins=False)

    elif args.step == "tier2":
        tmp = os.path.join("runs", "tier2.json")
        secs = int((args.minutes or 2) * 60)
        run([PY, script("solver2.py"), args.world, tmp, "--engine", engine(), "--seconds", str(secs)])
        keep_best(world, tmp, "plan-tier2.json", coins=False)

    else:
        secs = int((args.minutes or 5) * 60)
        eng = engine()
        routes = os.path.join("runs", "routes.json")
        for f in os.listdir("runs"):
            if re.fullmatch(r"routes\.w\d+(-ck)?\.json", f):
                os.remove(os.path.join("runs", f))
        cmd = [PY, script("solver2.py"), args.world, routes, "--engine", eng,
               "--seconds", str(secs), "--coin-value", "0.3", "--stack", "--keep-all"]
        if eng == "c":
            cmd += ["--workdir", os.path.join("runs", "work")]
        if args.start:
            cmd += ["--init", args.start, "--t0", "12"]
        run(cmd)
        # Buy cocktails for every worker's routes and keep the highest real score.
        best = None
        for f in sorted(os.listdir("runs")):
            if not re.fullmatch(r"routes\.w\d+\.json", f):
                continue
            src = os.path.join("runs", f)
            ck = src[:-5] + "-ck.json"
            run([PY, script("add_cocktails.py"), args.world, src, ck, "--loose", "--stack"])
            r = check(world, ck, coins=True)
            print(f"  {f}: {r['score']} points")
            if best is None or r["score"] > best[0]:
                best = (r["score"], ck)
        keep_best(world, best[1], "plan-tier3.json", coins=True)


if __name__ == "__main__":
    main()
