#!/usr/bin/env python3
"""Print the Workflow args for one wave: {"wave": N, "modules": [{"id", "chunks": [...]}, ...]}.

Chunks already closed in manifest/chunks.csv (done, replaced, dropped) are skipped, so a re-run continues where it
stopped. Within a module, chunks run schema -> delta -> the rest in chunks.csv order (api -> script -> web ->
package -> knowledge, then tests). Rows with status `held` are in no chunk, so they are never scheduled.

The schema chunks of a re-pin (platform.schema.NN, wave 0) must land before any module's delta: while one is open,
`wave_args.py 0` (without --module, or with --module platform) prints only the schema chunks; pass --all to
print the whole wave anyway. Run the schema pass through port_wave.js, land it, then run wave 0 again for the
module deltas.

Usage: python3 docs/port/tools/wave_args.py <wave> [--module <id> ...] [--accounted <pinned tree>] [--all]
"""

import argparse
import csv
import json
import subprocess
import sys
from pathlib import Path

from pin import head_tree

MANIFEST = Path(__file__).resolve().parent.parent / "manifest"
CLOSED = ("done", "replaced", "dropped")
LAYER_RANK = {"schema": 0, "delta": 1}


def main() -> None:
  ap = argparse.ArgumentParser()
  ap.add_argument("wave", type=int)
  ap.add_argument("--module", action="append", default=[])
  ap.add_argument("--accounted", default=str(head_tree()), help="the pinned Accounted tree (default: docs/port/PIN head)")
  ap.add_argument("--all", action="store_true", help="wave 0: print the module chunks even while schema chunks are open")
  args = ap.parse_args()
  inventory = [sys.executable, str(Path(__file__).with_name("inventory.py")), "--accounted", args.accounted]
  subprocess.run(inventory, check=True, stdout=subprocess.DEVNULL)
  with (MANIFEST / "chunks.csv").open() as f:
    rows = [r for r in csv.DictReader(f) if int(r["wave"]) == args.wave and r["status"] not in CLOSED]
  if args.wave == 0 and not args.all and any(r["layer"] == "schema" for r in rows) and (not args.module or "platform" in args.module):
    rows = [r for r in rows if r["layer"] == "schema"]
    print("wave 0: schema chunks are open, printing only them (land them, then rerun for the rest)", file=sys.stderr)
  modules: dict[str, list[dict]] = {}
  for i, row in sorted(enumerate(rows), key=lambda ir: (LAYER_RANK.get(ir[1]["layer"], 2), ir[0])):
    if args.module and row["module"] not in args.module:
      continue
    modules.setdefault(row["module"], []).append(
      {"id": row["chunk"], "layer": row["layer"], "files": int(row["files"]), "lines": int(row["lines"])}
    )
  order = list(dict.fromkeys(r["module"] for r in rows))
  print(json.dumps({"wave": args.wave, "modules": [{"id": m, "chunks": modules[m]} for m in order if m in modules]}))


if __name__ == "__main__":
  main()
