#!/usr/bin/env python3
"""Print the Workflow args for one wave: {"wave": N, "modules": [{"id", "chunks": [...]}, ...]}.

Chunks already marked done in manifest/chunks.csv are skipped, so a re-run continues where it stopped.
Within a module, chunks are ordered api -> script -> web -> package -> knowledge (the order in chunks.csv).

Usage: python3 docs/port/tools/wave_args.py <wave> [--module <id> ...] [--accounted <source tree>]
"""

import argparse
import csv
import json
import subprocess
import sys
from pathlib import Path

MANIFEST = Path(__file__).resolve().parent.parent / "manifest"


def main() -> None:
  ap = argparse.ArgumentParser()
  ap.add_argument("wave", type=int)
  ap.add_argument("--module", action="append", default=[])
  ap.add_argument("--accounted", help="Accounted source tree, passed on to inventory.py")
  args = ap.parse_args()
  inventory = [sys.executable, str(Path(__file__).with_name("inventory.py"))]
  if args.accounted:
    inventory += ["--accounted", args.accounted]
  subprocess.run(inventory, check=True, stdout=subprocess.DEVNULL)
  modules: dict[str, list[dict]] = {}
  with (MANIFEST / "chunks.csv").open() as f:
    for row in csv.DictReader(f):
      if int(row["wave"]) != args.wave or row["status"] in ("done", "replaced", "dropped"):
        continue
      if args.module and row["module"] not in args.module:
        continue
      modules.setdefault(row["module"], []).append(
        {"id": row["chunk"], "layer": row["layer"], "files": int(row["files"]), "lines": int(row["lines"])}
      )
  print(json.dumps({"wave": args.wave, "modules": [{"id": m, "chunks": c} for m, c in modules.items()]}))


if __name__ == "__main__":
  main()
