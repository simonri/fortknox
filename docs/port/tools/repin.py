"""Move the port's manifest from one Accounted pin to the next (inventory.py --repin; docs/port/README.md "Re-pinning").

Chunk ids are status keys, so a re-pin never renumbers: inventory.py keeps every existing file in its chunk and
numbers new files after the existing chunks. What changed upstream is expressed in statuses instead, written once
into the status overlay (manifest/status/<module>.csv), in whichever file already holds a key:

- a done or replaced row whose file changed upstream becomes `delta` (open), its note prefixed
  `delta <base>..<head>: +X/-Y`; a deleted file's done row becomes `delta` ("deleted upstream"), a todo one `dropped`;
- a renamed file's rows move to the new path with their status and chunk (the note names the old path);
- routes, pages and tests rows follow their file; for mcp_tools, crons, events, env, i18n and npm_deps, rows gone
  upstream become `delta` (done) or `dropped` (todo);
- db_objects compare the definition hashes of docs/port/schema/base (the base replay) and docs/port/schema (head):
  changed or dropped done objects become `delta`, new ones are todo;
- the HELD rows become `held`: open, but in no chunk, until the user decides.

The delta rows that need work in a closed chunk are listed in manifest/delta.csv (frozen at the re-pin) and cut into
chunks: schema-level objects (tables, kept SQL functions, triggers, seeds) into `platform.schema.NN` (wave 0, before
any module delta), everything else into `<module>.delta.NN` (the module's wave, before its new todo chunks).
"""

from __future__ import annotations

import csv
import difflib
import io
import re
import subprocess
from collections import defaultdict
from pathlib import Path

from pin import PIN_FILE

CHUNK_LINES = 3500
CLOSED = ("done", "replaced", "dropped")
DONE = ("done", "replaced")
DELTA_FIELDS = ["chunk", "table", "key", "module", "change", "added", "removed", "old_path"]
# Dispositions whose objects live in Fortknox's schema (Alembic revisions), so their deltas are schema chunks.
SCHEMA_DISPOSITIONS = ("sql_integrity", "sql_keep", "python_or_sql_review", "follows_function")
TYPE_ORDER = {"table": 0, "function": 1, "trigger": 2}

# Accounted's 2026-11-20 founder exception to Hard Rules 1 and 4 (migration 20261120140000): the enforcement
# trigger bodies it changes and the support function it adds, with its test. Fortknox's CLAUDE.md forbids touching
# the migration-017 enforcement triggers, so nothing of it is scheduled until the user decides.
HELD_NOTE = ("NEEDS USER: Accounted's 2026-11-20 founder exception to hard rules 1 and 4 (support removal of an undone "
             "SIE import); not ported until the user approves")
HELD_FILES = ("tests/pg/support-remove-undone-sie-import.pg.test.ts",)
HELD_DB = ("function:enforce_journal_entry_immutability", "function:enforce_period_lock", "function:retain_sie_batch_entry",
           "function:support_remove_undone_sie_import")


# ---------------------------------------------------------------------------------------------------- git changes

def git_changes(git: Path, base: str, head: str) -> dict:
  """The file changes base..head: {"modified": {path: (added, removed)}, "deleted": {path: removed},
  "renamed": {new: (old, similarity, added, removed)}, "added": {path}}."""
  def run(*args: str) -> str:
    return subprocess.run(["git", "-C", str(git), "-c", "diff.renameLimit=30000", "diff", "-M", "-z", *args, base, head],
                          check=True, capture_output=True, text=True).stdout

  numstat: dict[str, tuple[int, int]] = {}
  parts = run("--numstat").split("\0")
  i = 0
  while i < len(parts) - 1:
    added, removed, path = parts[i].split("\t", 2)
    counts = (0 if added == "-" else int(added), 0 if removed == "-" else int(removed))
    if path == "":  # a rename: the old and the new path follow
      numstat[parts[i + 2]] = counts
      i += 3
    else:
      numstat[path] = counts
      i += 1
  out = {"modified": {}, "deleted": {}, "renamed": {}, "added": set()}
  parts = run("--name-status").split("\0")
  i = 0
  while i < len(parts) - 1:
    status = parts[i]
    if status.startswith("R"):
      old, new = parts[i + 1], parts[i + 2]
      out["renamed"][new] = (old, int(status[1:]), *numstat.get(new, (0, 0)))
      i += 3
      continue
    path = parts[i + 1]
    if status == "M":
      out["modified"][path] = numstat.get(path, (0, 0))
    elif status == "D":
      out["deleted"][path] = numstat.get(path, (0, 0))[1]
    elif status == "A":
      out["added"].add(path)
    i += 2
  return out


# ---------------------------------------------------------------------------------------------------- overlay

class Overlay:
  """Line-preserving editor of manifest/status/*.csv: untouched records are written back byte for byte."""

  HEADER = ["table", "key", "status", "notes"]

  def __init__(self, folder: Path) -> None:
    self.folder = folder
    self.files: dict[str, list[list]] = {}
    self.index: dict[tuple[str, str], tuple[str, int]] = {}
    for f in sorted(folder.glob("*.csv")):
      self._load(f.name)

  def _load(self, name: str) -> None:
    lines = (self.folder / name).read_text().splitlines(keepends=True)
    reader = csv.reader(lines)
    records, start = [], 0
    for rec in reader:
      records.append([rec, "".join(lines[start:reader.line_num]), False])
      start = reader.line_num
    self.files[name] = records
    for i, (rec, _, _) in enumerate(records[1:], 1):
      if len(rec) >= 2:
        self.index[(rec[0], rec[1])] = (name, i)

  def get(self, table: str, key: str) -> dict | None:
    loc = self.index.get((table, key))
    if not loc:
      return None
    rec = self.files[loc[0]][loc[1]][0]
    return {"status": rec[2] if len(rec) > 2 else "", "notes": ",".join(rec[3:])}

  def set(self, table: str, key: str, status: str, notes: str, module: str) -> None:
    loc = self.index.get((table, key))
    if loc is None:
      name = f"{module}.csv"
      if name not in self.files:
        self.files[name] = [[self.HEADER, ",".join(self.HEADER) + "\n", False]]
      self.files[name].append([[table, key, status, notes], "", True])
      self.index[(table, key)] = (name, len(self.files[name]) - 1)
      return
    entry = self.files[loc[0]][loc[1]]
    entry[0] = [table, key, status, notes]
    entry[2] = True

  def rekey(self, table: str, old: str, new: str) -> bool:
    loc = self.index.pop((table, old), None)
    if loc is None:
      return False
    entry = self.files[loc[0]][loc[1]]
    rec = entry[0]
    entry[0] = [table, new, rec[2] if len(rec) > 2 else "", ",".join(rec[3:])]
    entry[2] = True
    self.index[(table, new)] = loc
    return True

  def save(self) -> None:
    for name, records in self.files.items():
      if not any(touched for _, _, touched in records):
        continue
      out = io.StringIO()
      w = csv.writer(out, lineterminator="\n")
      for rec, raw, touched in records:
        if touched:
          w.writerow(rec)
        else:
          if raw and not raw.endswith("\n"):
            raw += "\n"
          out.write(raw)
      (self.folder / name).write_text(out.getvalue())


# ---------------------------------------------------------------------------------------------------- transitions

def _prefix(note: str, old: str) -> str:
  return f"{note}; {old}" if old else note


def apply_renames(change: dict, prev: dict, editor: Overlay, pin: dict) -> None:
  """A renamed file keeps its rows: re-key them (generated CSVs in memory, status overlay on disk) to the new path."""
  for new, (old, sim, _, _) in change["renamed"].items():
    for table in ("files", "routes", "pages", "tests"):
      rows = prev[table]
      if old not in rows:
        continue
      row = dict(rows.pop(old))
      row["path" if table == "files" else "file"] = new
      rows[new] = row
      note = f"renamed upstream from {old} ({pin['base']}..{pin['head']}, similarity {sim}%)"
      if editor.rekey(table, old, new):
        cur = editor.get(table, new)
        editor.set(table, new, cur["status"], _prefix(note, cur["notes"]), row["module"])
      else:
        status = row.get("status") or "todo"
        if status == "replaced" and row.get("module") == "tooling":
          continue
        editor.set(table, new, status, _prefix(note, row.get("notes", "")), row["module"])


def _status(editor: Overlay, prev_rows: dict, key: str, table: str) -> tuple[str, str, bool]:
  """(status, notes, from_overlay) of a row as the manifest has it now."""
  cur = editor.get(table, key)
  if cur is not None:
    return cur["status"], cur["notes"], True
  row = prev_rows.get(key, {})
  return row.get("status") or "todo", row.get("notes", ""), False


def _dump_sections(path: Path | None) -> dict[str, list[str]]:
  """Lines of each object in a pg_dump --schema-only file, keyed as db_objects keys (a table collects its
  columns, defaults, constraints, indexes and comments; a function all its overloads)."""
  out: dict[str, list[str]] = defaultdict(list)
  if path is None or not path.exists():
    return out
  header = re.compile(r"^-- Name: (?P<name>.+?); Type: (?P<type>[A-Z ]+); Schema: public;")
  key = None
  for line in path.read_text().splitlines():
    m = header.match(line)
    if m:
      name, typ = m["name"], m["type"]
      if typ == "FUNCTION":
        key = "function:" + name.split("(", 1)[0]
      elif typ == "TABLE":
        key = f"table:{name}"
      elif typ in ("CONSTRAINT", "FK CONSTRAINT", "DEFAULT"):
        key = "table:" + name.split(" ", 1)[0]
      elif typ == "TRIGGER":
        t, trg = name.split(" ", 1)
        key = f"trigger:{t}.{trg}"
      elif typ == "POLICY":
        t, pol = name.split(" ", 1)
        key = f"policy:{t}.{pol}"
      elif typ == "INDEX":
        key = "index"
      elif typ == "COMMENT" and name.startswith(("TABLE ", "COLUMN ")):
        key = "table:" + name.split(" ", 1)[1].split(".", 1)[0]
      else:
        key = None
      continue
    if key == "index":
      m = re.search(r" ON (?:ONLY )?public\.([a-z0-9_]+)", line)
      if m:
        out[f"table:{m[1]}"].append(line)
      continue
    if key and line and line != "--":
      out[key].append(line)
  return out


def _size(old: list[str], new: list[str]) -> tuple[int, int]:
  added = removed = 0
  for line in difflib.unified_diff(old, new, lineterm="", n=0):
    if line.startswith("+") and not line.startswith("+++"):
      added += 1
    elif line.startswith("-") and not line.startswith("---"):
      removed += 1
  return added, removed


def _catalog(schema: Path) -> dict[str, str]:
  """db_objects key -> definition hash (a function: its overloads' hashes; a table: columns, constraints, indexes and
  the seeded rows)."""
  out: dict[str, list[str]] = defaultdict(list)
  def psv(name: str) -> list[list[str]]:
    path = schema / name
    return [l.split("|") for l in path.read_text().splitlines()] if path.exists() else []
  for c in psv("tables.psv"):
    out[f"table:{c[0]}"].append(f"{c[3]}/{c[4] if len(c) > 4 else ''}")
  for c in psv("functions.psv"):
    out[f"function:{c[0]}"].append(c[7])
  for c in psv("triggers.psv"):
    out[f"trigger:{c[0]}.{c[1]}"].append(c[3])
  for c in psv("policies.psv"):
    out[f"policy:{c[0]}.{c[1]}"].append(c[4])
  return {k: "+".join(sorted(v)) for k, v in out.items()}


def repin(change: dict, pin: dict, prev: dict, rows: dict, editor: Overlay, in_done_chunk: list[dict], chunk_status,
          mod_by_id: dict, base_schema: Path, head_schema: Path, base_schema_sql: Path | None, base_tree: Path,
          head_tree: Path) -> None:
  base, head = pin["base"], pin["head"]
  span = f"{base}..{head}"
  delta: list[dict] = []
  done_chunks = {c for c in set(prev["chunks"]) if chunk_status(c) in DONE}
  file_module = {r["path"]: r["module"] for r in rows["files"]}
  file_chunk = {r["path"]: r.get("chunk", "") for r in rows["files"]}
  for k, r in prev["files"].items():
    file_module.setdefault(k, r["module"])
    file_chunk.setdefault(k, r.get("chunk", ""))

  def mark(table: str, key: str, module: str, status: str, note: str) -> None:
    editor.set(table, key, status, note, module)

  def track(table: str, key: str, module: str, kind: str, added: int, removed: int, old_path: str = "", layer: str = "delta") -> None:
    delta.append({"table": table, "key": key, "module": "platform" if layer == "schema" else module, "change": kind,
                  "added": added, "removed": removed, "old_path": old_path, "layer": layer})

  # Files and the rows that follow them (routes, pages, tests).
  def file_rows(path: str):
    for table in ("files", "routes", "pages", "tests"):
      if path in prev[table]:
        yield table

  changed: dict[str, tuple[str, int, int, str]] = {}
  for path, (a, d) in change["modified"].items():
    changed[path] = ("modified", a, d, "")
  for new, (old, sim, a, d) in change["renamed"].items():
    if sim < 100:
      changed[new] = ("renamed", a, d, old)
  for path, (kind, a, d, old) in sorted(changed.items()):
    in_delta_chunk = False
    for table in file_rows(path):
      status, notes, overlaid = _status(editor, prev[table], path, table)
      if status not in DONE or (not overlaid and prev[table][path].get("module") == "tooling"):
        continue
      mark(table, path, file_module.get(path, prev[table][path].get("module", "")), "delta", _prefix(f"delta {span}: +{a}/-{d}", notes))
      in_delta_chunk |= table == "files"
    if in_delta_chunk and file_chunk.get(path) in done_chunks:
      track("files", path, file_module[path], kind, a, d, old)
  for path, d in sorted(change["deleted"].items()):
    in_delta_chunk = False
    for table in file_rows(path):
      status, notes, overlaid = _status(editor, prev[table], path, table)
      module = prev[table][path].get("module", "")
      if not overlaid and module == "tooling":
        status = "replaced"
      if status == "done":
        mark(table, path, module, "delta", _prefix("deleted upstream: remove or re-home the Fortknox port (check for a renamed/moved successor)", notes))
        in_delta_chunk |= table == "files"
      elif status == "replaced":
        mark(table, path, module, "replaced", _prefix(f"deleted upstream at {head}", notes))
      elif status == "todo":
        mark(table, path, module, "dropped", _prefix(f"deleted upstream at {head}", notes))
    if in_delta_chunk and file_chunk.get(path) in done_chunks:
      track("files", path, file_module[path], "deleted", 0, d)
  for t in in_done_chunk:
    track("files", t["path"], t["module"], "new", int(t["lines"]), 0)
  for path in HELD_FILES:
    for table in ("files", "tests"):
      if any(r.get("path", r.get("file")) == path for r in rows[table]):
        _, notes, _ = _status(editor, prev[table], path, table)
        mark(table, path, file_module.get(path, "platform"), "held", _prefix(HELD_NOTE, notes))

  # Rows that are not files: gone upstream (or a changed cron schedule).
  for table, key in (("mcp_tools", "tool"), ("crons", "path"), ("events", "event"), ("env", "var"), ("i18n", "namespace"), ("npm_deps", "package")):
    head_rows = {r[key]: r for r in rows[table]}
    for k, old in prev[table].items():
      status, notes, overlaid = _status(editor, prev[table], k, table)
      module = old.get("module", "")
      if k not in head_rows:
        if module == "tooling" and not overlaid:
          continue
        if status == "done":
          mark(table, k, module, "delta", _prefix("removed upstream", notes))
          track(table, k, module, "removed", 0, 0)
        elif status == "replaced":
          mark(table, k, module, "replaced", _prefix(f"removed upstream at {head}", notes))
        elif status == "todo":
          mark(table, k, module, "dropped", _prefix(f"removed upstream at {head}", notes))
      elif table == "crons" and status in DONE and head_rows[k]["schedule"] != old["schedule"]:
        mark(table, k, module, "delta", _prefix(f"delta {span}: schedule {old['schedule']} -> {head_rows[k]['schedule']}", notes))
        track(table, k, module, "modified", 0, 0)

  # Registries that list every row of a table and are already done: the cron table (PLAN 4.5, events) gives each cron
  # an actor or a placeholder on its schedule, and auth's MFA gate names the public /api/v1 segments.
  for row in registry_delta(prev, rows):
    track(*row)

  # DB objects: definition hashes of the two replays.
  base_cat, head_cat = _catalog(base_schema), _catalog(head_schema)
  base_sql, head_sql = _dump_sections(base_schema_sql), _dump_sections(head_schema / "accounted_public_schema.sql")
  head_db = {r["key"]: r for r in rows["db_objects"]}
  prev_db = prev["db_objects"]
  for k in sorted(set(base_cat) | set(head_cat)):
    row = head_db.get(k) or prev_db.get(k) or {}
    module, disp = row.get("module", "platform"), row.get("disposition", "")
    typ = k.split(":", 1)[0]
    schema_level = typ in ("table", "trigger") or disp in SCHEMA_DISPOSITIONS
    a, d = _size(base_sql.get(k, []), head_sql.get(k, []))
    status, notes, _ = _status(editor, prev_db, k, "db_objects")
    if k in HELD_DB:
      mark("db_objects", k, module, "held", _prefix(HELD_NOTE, notes))
      continue
    if k not in base_cat:
      if schema_level:
        mark("db_objects", k, "platform", "todo", f"new at {head}")
        track("db_objects", k, module, "new", a, d, layer="schema")
    elif k not in head_cat:
      if status in DONE:
        mark("db_objects", k, module, "delta", _prefix("dropped upstream", notes))
        track("db_objects", k, module, "removed", a, d, layer="schema" if schema_level else "delta")
      elif status == "todo":
        mark("db_objects", k, module, "dropped", _prefix(f"dropped upstream at {head}", notes))
    elif base_cat[k] != head_cat[k] and status in DONE:
      mark("db_objects", k, module, "delta", _prefix(f"delta {span}: +{a}/-{d}", notes))
      track("db_objects", k, module, "modified", a, d, layer="schema" if schema_level else "delta")

  # A todo chunk whose files are all gone upstream has nothing left to port.
  members: dict[str, list[str]] = defaultdict(list)
  for path, cid in file_chunk.items():
    members[cid].append(path)
  for cid, old in prev["chunks"].items():
    if chunk_status(cid) == "todo" and members.get(cid) and all(p in change["deleted"] for p in members[cid]):
      mark("chunks", cid, old["module"], "dropped", f"every file deleted upstream at {head}")

  # Cut the delta rows into chunks: schema rows first (wave 0), then each module's.
  schema_rows = [r for r in delta if r["layer"] == "schema"]
  module_rows = [r for r in delta if r["layer"] == "delta"]
  schema_rows.sort(key=lambda r: (TYPE_ORDER.get(r["key"].split(":", 1)[0], 9), r["key"]))
  _cut(schema_rows, "platform", "schema")
  by_module: dict[str, list[dict]] = defaultdict(list)
  for r in module_rows:
    by_module[r["module"]].append(r)
  for module, rs in sorted(by_module.items(), key=lambda kv: (mod_by_id.get(kv[0], {"wave": 9})["wave"], kv[0])):
    rs.sort(key=lambda r: (0 if r["table"] == "files" else 1, r["key"]))
    _cut(rs, module, "delta")
  ordered = schema_rows + [r for m, rs in sorted(by_module.items(), key=lambda kv: (mod_by_id.get(kv[0], {"wave": 9})["wave"], kv[0])) for r in rs]
  for t in in_done_chunk:
    t["chunk"] = next(r["chunk"] for r in ordered if r["table"] == "files" and r["key"] == t["path"])
  write_delta(Path(editor.folder).parent / "delta.csv", ordered)
  editor.save()
  _mark_pin(pin)


def registry_delta(prev: dict, rows: dict) -> list[tuple]:
  """(table, key, module, change, added, removed) rows for the done registries a new pin makes stale: a cron new
  upstream or a todo cron whose schedule changed (its events placeholder), and a route of a public /api/v1 segment
  new upstream (auth's ACCOUNTED_PUBLIC_V1_SEGMENTS)."""
  out = []
  for r in rows["crons"]:
    old = prev["crons"].get(r["path"])
    if old is None:
      out.append(("crons", r["path"], "events", "new", 0, 0))
    elif old["schedule"] != r["schedule"] and (old.get("status") or "todo") == "todo":
      out.append(("crons", r["path"], "events", "modified", 0, 0))
  segments = {r["url"].split("/")[3] for r in prev["routes"].values() if r.get("public_v1") == "yes"}
  for r in rows["routes"]:
    if r.get("public_v1") == "yes" and r["url"].split("/")[3] not in segments and r["file"] not in prev["routes"]:
      out.append(("routes", r["file"], "auth", "new", 0, 0))
  return out


def _cut(rows: list[dict], module: str, layer: str) -> list[dict]:
  n, cur = 1, 0
  for i, r in enumerate(rows):
    size = int(r["added"]) + int(r["removed"])
    if i and cur + size > CHUNK_LINES:
      n, cur = n + 1, 0
    r["chunk"] = f"{module}.{layer}.{n:02d}"
    cur += size
  return rows


def _mark_pin(pin: dict) -> None:
  if pin["base"] == pin["head"]:
    return
  text = PIN_FILE.read_text()
  text = re.sub(r"^repinned=.*\n", "", text, flags=re.M)
  PIN_FILE.write_text(text + f"repinned={pin['head']}\n")


# ---------------------------------------------------------------------------------------------------- delta.csv

def write_delta(path: Path, rows: list[dict]) -> None:
  if not rows:
    return
  with path.open("w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=DELTA_FIELDS, extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    w.writerows(rows)


def read_delta(path: Path) -> list[dict]:
  if not path.exists():
    return []
  with path.open() as f:
    return list(csv.DictReader(f))


def delta_chunk_rows(rows: list[dict], mod_by_id: dict) -> list[dict]:
  chunks: dict[str, list[dict]] = {}
  for r in rows:
    chunks.setdefault(r["chunk"], []).append(r)
  out = []
  for cid, rs in chunks.items():
    module, layer, _ = cid.split(".")
    out.append({"chunk": cid, "module": module, "layer": layer, "wave": 0 if layer == "schema" else mod_by_id.get(module, {"wave": 9})["wave"],
                "files": len(rs), "lines": sum(int(r["added"]) + int(r["removed"]) for r in rs),
                "first": rs[0]["key"], "last": rs[-1]["key"]})
  return out
