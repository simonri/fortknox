#!/usr/bin/env python3
"""Print the Workflow args for one wave: {"wave": N, "modules": [{"id", "chunks": [...]}, ...]}.

Chunks already closed in manifest/chunks.csv (done, replaced, dropped) are skipped, so a re-run continues where it
stopped. Within a module, chunks run schema -> delta -> the rest in chunks.csv order (api -> script -> web ->
package -> knowledge, then tests). Rows with status `held` are in no chunk, so they are never scheduled.

The schema chunks of a re-pin (platform.schema.NN, wave 0) must land before any module's delta: while one is open,
`wave_args.py 0` (without --module, or with --module platform) prints only the schema chunks; pass --all to
print the whole wave anyway. Run the schema pass through port_wave.js, land it, then run wave 0 again for the
module deltas.

A chunk bigger than --part-lines (default 1800) also gets `parts`: its rows split, in path order, into lists of
row keys of at most that many lines (diff lines for delta and schema chunks), each ported by a fresh agent. Agent
cost grows with the square of a session's length, so smaller sessions port the same rows for fewer tokens.

--skip <chunk id> (repeatable, or --skip-file with one id per line) leaves out chunks already finished on a module
branch but not yet landed; a module whose chunks are all skipped stays in the output with no chunks, so the
workflow still gates and lands it.

Usage: python3 docs/port/tools/wave_args.py <wave> [--module <id> ...] [--accounted <pinned tree>] [--all]
         [--part-lines N] [--skip <chunk> ...] [--skip-file <path>] [--parts-dir <dir>]

With --parts-dir the parts are written to <dir>/<chunk>.json (frozen for the wave: rerunning wave_args mid-wave
would split the rows still open differently) and `parts` is their count; pass the same dir as `partsDir` in the args.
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
TEST_KINDS = ("test", "pg_test", "e2e")


def chunk_rows(chunk: dict) -> list[tuple[str, int]]:
  """The chunk's open source rows as (key, size), in path order. Tests travel with the part that ports their subject."""
  if chunk["layer"] in LAYER_RANK:
    with (MANIFEST / "delta.csv").open() as f:
      rows = [(f"{r['table']}:{r['key']}" if r["table"] == "db_objects" else r["key"], int(r["added"] or 0) + int(r["removed"] or 0) + 10)
              for r in csv.DictReader(f) if r["chunk"] == chunk["id"]]
  else:
    with (MANIFEST / "files.csv").open() as f:
      rows = [(r["path"], int(r["lines"] or 0)) for r in csv.DictReader(f)
              if r["chunk"] == chunk["id"] and r["status"] not in CLOSED and (chunk["layer"] == "tests" or r["kind"] not in TEST_KINDS)]
  return sorted(rows)


def split(rows: list[tuple[str, int]], limit: int) -> list[list[str]]:
  parts: list[list[str]] = [[]]
  size = 0
  for key, n in rows:
    if parts[-1] and size + n > limit:
      parts.append([])
      size = 0
    parts[-1].append(key)
    size += n
  return parts


def main() -> None:
  ap = argparse.ArgumentParser()
  ap.add_argument("wave", type=int)
  ap.add_argument("--module", action="append", default=[])
  ap.add_argument("--accounted", default=str(head_tree()), help="the pinned Accounted tree (default: docs/port/PIN head)")
  ap.add_argument("--all", action="store_true", help="wave 0: print the module chunks even while schema chunks are open")
  ap.add_argument("--part-lines", type=int, default=1800, help="split chunks bigger than this into parts (0: never)")
  ap.add_argument("--skip", action="append", default=[], help="a chunk finished on its module branch, not yet landed")
  ap.add_argument("--skip-file", help="file with one chunk id to skip per line")
  ap.add_argument("--parts-dir", help="write each split chunk's parts to <dir>/<chunk>.json and print only their count,"
                  " which keeps the args small (the port agent reads its part's keys from the file)")
  args = ap.parse_args()
  skip = set(args.skip)
  if args.skip_file:
    skip |= {line.strip() for line in Path(args.skip_file).read_text().splitlines() if line.strip()}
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
    chunks = modules.setdefault(row["module"], [])
    if row["chunk"] in skip:
      continue
    chunk = {"id": row["chunk"], "layer": row["layer"], "files": int(row["files"]), "lines": int(row["lines"])}
    if args.part_lines and chunk["lines"] > args.part_lines:
      parts = split(chunk_rows(chunk), args.part_lines)
      if len(parts) > 1:
        if args.parts_dir:
          Path(args.parts_dir).mkdir(parents=True, exist_ok=True)
          (Path(args.parts_dir) / f"{chunk['id']}.json").write_text(json.dumps(parts, indent=1) + "\n")
          chunk["parts"] = len(parts)
        else:
          chunk["parts"] = parts
    chunks.append(chunk)
  order = list(dict.fromkeys(r["module"] for r in rows))
  print(json.dumps({"wave": args.wave, "modules": [{"id": m, "chunks": modules[m]} for m in order if m in modules]}))


if __name__ == "__main__":
  main()
