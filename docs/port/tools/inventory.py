#!/usr/bin/env python3
"""Generate the Accounted -> Fortknox coverage manifest.

Usage:
  python3 docs/port/tools/inventory.py --accounted ~/.cache/fortknox/accounted-<head> [--check] [--require-done]
  python3 docs/port/tools/inventory.py --repin --base-schema-sql <previous accounted_public_schema.sql>

Reads the pinned Accounted tree (docs/port/PIN `head`; always pass it with --accounted, RULINGS ruling 15) and
docs/port/schema/*.psv (DB objects dumped from a full migration replay, see docs/port/schema/README.md), assigns
every item to a module from docs/port/modules.toml and writes docs/port/manifest/*.csv plus
docs/port/modules/<id>.md briefs.

Status columns are preserved across regenerations: a row keeps its status/notes if its key still exists, and a
row whose key is gone upstream is kept while a status overlay row holds it. Chunk ids are stable: a file that has
a files.csv row keeps its module, layer and chunk, and new files get new chunk numbers after the highest one of
their module and layer. --check exits non-zero if any row is UNMAPPED or a status key sits in two status files;
--require-done if any row is still open (todo, delta, held).

--repin moves the manifest from PIN `base` to PIN `head` once (tools/repin.py): it rewrites the status overlay
(done rows changed upstream become `delta`, rows deleted upstream `delta` or `dropped`) and writes the frozen
delta listing manifest/delta.csv, whose rows form the `<module>.delta.NN` and `platform.schema.NN` chunks.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import tomllib
from collections import defaultdict
from pathlib import Path

import repin
from pin import GIT_SOURCE, read_pin, tree

PORT = Path(__file__).resolve().parent.parent
MANIFEST = PORT / "manifest"
BRIEFS = PORT / "modules"
SCHEMA = PORT / "schema"

SOURCE_ROOTS = ["src", "packages", "scripts", "tests", "packs", "skills", "public", ".claude", "docs",
                "supabase/bootstrap.sql", "supabase/config.toml", "registry", "docker", ".compliance",
                "extensions.config.json", "DECISIONS.md", "CLAUDE.md", "AGENTS.md", "LICENSE", "NOTICE", "README.md"]
SKIP_DIRS = {"node_modules", ".next", "__pycache__", "_generated_cache"}
SKIP_PATH_PREFIXES = ("supabase/migrations/", "docs/decisions/", "docs/archive/")
TEXT_EXT = {".ts", ".tsx", ".mts", ".mjs", ".js", ".json", ".md", ".yaml", ".yml", ".sql", ".sh", ".css",
            ".txt", ".toml", ".csv", ".xml", ".html", ".py"}

# How each Accounted npm dependency is replaced. api: = Python package in services/api, web: = apps/web.
REPLACEMENTS = {
  "@ai-sdk/openai-compatible": "api: OpenRouter client (api/ai, httpx), OpenAI-compatible endpoint setting",
  "@anthropic-ai/bedrock-sdk": "api: OpenRouter (anthropic/* models); no Bedrock",
  "@anthropic-ai/sdk": "api: OpenRouter (anthropic/* models) via api/ai; tool-use loop ported to OpenRouter's OpenAI-style tools",
  "@firecrawl/anydoc": "api: python-docx + openpyxl + odfpy text extraction in api/documents/read (office formats)",
  "@hookform/resolvers": "web: keep (react-hook-form + zod stay in ported forms)",
  "@radix-ui/react-checkbox": "web: @fortknox/ui (shadcn)", "@radix-ui/react-dialog": "web: @fortknox/ui (shadcn)",
  "@radix-ui/react-dropdown-menu": "web: @fortknox/ui (shadcn)", "@radix-ui/react-label": "web: @fortknox/ui (shadcn)",
  "@radix-ui/react-progress": "web: @fortknox/ui (shadcn)", "@radix-ui/react-select": "web: @fortknox/ui (shadcn)",
  "@radix-ui/react-slot": "web: @fortknox/ui (shadcn)", "@radix-ui/react-switch": "web: @fortknox/ui (shadcn)",
  "@radix-ui/react-tabs": "web: @fortknox/ui (shadcn)", "@radix-ui/react-toast": "web: @fortknox/ui (shadcn, sonner if already in Bessel)",
  "@radix-ui/react-tooltip": "web: @fortknox/ui (shadcn)",
  "@react-pdf/renderer": "api: WeasyPrint + Jinja2 HTML/CSS templates in api/common/pdf; text-parity tests via pypdfium2",
  "@supabase/ssr": "removed: Auth0 SPA SDK on web, FastAPI auth deps on api",
  "@supabase/supabase-js": "api: SQLAlchemy async repositories; web: @fortknox/client + TanStack Query",
  "@tailwindcss/typography": "web: keep", "@upstash/ratelimit": "api: Redis rate limiter (api/rate_limit)",
  "@upstash/redis": "api: redis-py (Bessel's api/redis)", "@vercel/speed-insights": "removed (no Vercel); PostHog web vitals",
  "ai": "api: OpenRouter client; web streaming via SSE from FastAPI",
  "class-variance-authority": "web: keep", "clsx": "web: keep", "date-fns": "web: keep; api: python datetime + zoneinfo Europe/Stockholm",
  "framer-motion": "web: keep (motion) only where used", "fuse.js": "api: rapidfuzz; web: keep fuse.js for client-side search",
  "heic-convert": "api: pillow-heif", "ics": "api: icalendar", "js-yaml": "api: pyyaml",
  "jszip": "api: zipfile (stdlib)", "lucide-react": "web: keep", "mailparser": "api: email stdlib (policy=default)",
  "next": "web: TanStack Start; api: FastAPI", "next-intl": "web: use-intl (same ICU message format, same catalogs)",
  "next-themes": "web: Bessel theme provider", "nodemailer": "api: aiosmtplib in api/mailer (SMTP)",
  "pdf-lib": "api: pypdf (merge/stamp)", "posthog-js": "web: keep posthog-js", "posthog-node": "api: posthog (python)",
  "qrcode": "api: segno", "react": "web: keep", "react-dom": "web: keep", "react-hook-form": "web: keep in ported forms",
  "react-markdown": "web: keep", "recharts": "web: keep", "remark-gfm": "web: keep", "resend": "api: SMTP via aiosmtplib (user chose SMTP); inbound mail via IMAP/webhook adapter",
  "server-only": "removed", "sharp": "api: pillow", "stripe": "api: stripe (python)", "swr": "web: TanStack Query",
  "tailwind-merge": "web: keep", "three": "web: keep (sandbox visuals)", "unpdf": "api: pypdfium2",
  "web-push": "api: pywebpush", "xlsx": "api: openpyxl (read/write); web: none", "zod": "api: pydantic v2; web: keep zod in forms",
}

CHUNK_LINES = 3500
STATUS_FIELDS = ("status", "notes")


def load_modules() -> list[dict]:
  data = tomllib.loads((PORT / "modules.toml").read_text())
  mods = data["module"]
  for m in mods:
    m["_kw"] = re.compile(m.get("keywords", "^$"))
  return mods


def assign_path(mods: list[dict], rel: str) -> str:
  best, best_len = "UNMAPPED", -1
  for m in mods:
    for p in m["paths"]:
      if (rel == p or rel.startswith(p.rstrip("/") + "/") or (not p.endswith("/") and rel.startswith(p))) and len(p) > best_len:
        best, best_len = m["id"], len(p)
  return best


def assign_name(mods: list[dict], name: str, default: str = "UNMAPPED") -> str:
  """Longest keyword match wins; ties go to the later wave (more specific domain)."""
  best, score = default, (0, -1)
  for m in mods:
    if m["keywords"] == "^$":
      continue
    for match in m["_kw"].finditer(name):
      s = (len(match.group(0)), m["wave"])
      if s > score:
        best, score = m["id"], s
  return best


def count_lines(path: Path) -> int:
  if path.suffix not in TEXT_EXT:
    return 0
  try:
    with path.open("rb") as f:
      return sum(1 for _ in f)
  except OSError:
    return 0


def kind_of(rel: str) -> str:
  name = rel.rsplit("/", 1)[-1]
  if ".pg.test." in name:
    return "pg_test"
  if "/tool-pg/" in rel and ".test." in name:
    return "tool_test"
  if ".test." in name or "/__tests__/" in rel:
    return "test"
  if rel.startswith("src/app/") and name == "route.ts":
    return "route"
  if rel.startswith("src/app/") and name in ("page.tsx", "page.ts"):
    return "page"
  if rel.startswith("src/app/") and name in ("layout.tsx", "loading.tsx", "error.tsx", "not-found.tsx", "template.tsx"):
    return "layout"
  if rel.startswith("src/messages/"):
    return "messages"
  if rel.startswith("src/components/") or (rel.startswith("src/app/") and name.endswith(".tsx")):
    return "component"
  if rel.startswith("src/extensions/"):
    return "extension"
  if rel.startswith("src/"):
    return "lib"
  if rel.startswith("packages/"):
    return "package"
  if rel.startswith("scripts/"):
    return "script"
  if rel.startswith("packs/"):
    return "pack"
  if rel.startswith("skills/") or rel.startswith(".claude/skills/"):
    return "skill"
  if rel.startswith("public/"):
    return "asset"
  return "doc"


CLIENT_HINT = re.compile(r"^\s*['\"]use client['\"]", re.M)


def layer_of(kind: str, rel: str, text: str | None) -> str:
  if kind in ("page", "layout", "component", "messages", "asset"):
    return "web"
  if kind in ("route", "pg_test", "tool_test", "pack"):
    return "api"
  if kind in ("lib", "extension", "test"):
    name = rel.rsplit("/", 1)[-1]
    if text and CLIENT_HINT.search(text):
      return "web"
    if name.startswith("use-") or (name.endswith(".tsx") and "pdf" not in name.lower() and "template" not in name.lower()):
      return "web"
    if "/hooks/" in rel or "/components/" in rel:
      return "web"
    return "api"
  if kind in ("package", "skill"):
    return "package"
  if kind == "script":
    return "script"
  return "knowledge"


def route_url(rel: str) -> str:
  parts = rel[len("src/app/"):].split("/")[:-1]
  parts = [p for p in parts if not (p.startswith("(") and p.endswith(")"))]
  return "/" + "/".join(parts)


METHOD_RE = re.compile(r"export\s+(?:async\s+)?(?:const|function)\s+(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b")
TEST_CASE_RE = re.compile(r"^\s*(?:it|test)(?:\.each\([^)]*\))?\s*\(", re.M)
MCP_TOOL_RE = re.compile(r"name:\s*['\"]((?:gnubok|accounted)_[a-z0-9_]+)['\"]")
EVENT_RE = re.compile(r"\{\s*type:\s*'([a-z0-9_.]+)'")
IMPORT_RE = re.compile(r"from\s+['\"]@/lib/([a-z0-9-]+)")


def walk(acc: Path):
  for root in SOURCE_ROOTS:
    base = acc / root
    if base.is_file():
      yield base
      continue
    if not base.exists():
      continue
    for p in sorted(base.rglob("*")):
      if p.is_dir() or any(part in SKIP_DIRS for part in p.parts):
        continue
      yield p


def read_existing(path: Path, key: str) -> dict[str, dict]:
  if not path.exists():
    return {}
  with path.open() as f:
    return {r[key]: r for r in csv.DictReader(f)}


def load_overlay() -> dict[tuple[str, str], dict]:
  """Statuses written by executors: manifest/status/<module>.csv with columns table,key,status,notes.

  One file per module so parallel module branches never conflict. Later files win on duplicate keys."""
  out: dict[tuple[str, str], dict] = {}
  for f in sorted((MANIFEST / "status").glob("*.csv")):
    with f.open() as fh:
      for r in csv.DictReader(fh):
        out[(r["table"], r["key"])] = r
  return out


def overlay_duplicates() -> dict[tuple[str, str], list[str]]:
  """Keys written by more than one status file. load_overlay lets the later file win, so a merge that re-adds another
  module's row would silently override it; --check refuses that."""
  owners: dict[tuple[str, str], list[str]] = defaultdict(list)
  for f in sorted((MANIFEST / "status").glob("*.csv")):
    with f.open() as fh:
      for r in csv.DictReader(fh):
        if f.name not in owners[(r["table"], r["key"])]:
          owners[(r["table"], r["key"])].append(f.name)
  return {k: v for k, v in owners.items() if len(v) > 1}


OVERLAY: dict[tuple[str, str], dict] = {}


# Columns a row keeps from its previous generation, so a regeneration never moves a row to another module (whose
# status file holds it) or changes a decided disposition. files.csv keeps module, layer and chunk in main().
RETAINED = {"mcp_tools": ("module",), "crons": ("module",), "events": ("module",), "env": ("module",),
            "db_objects": ("module", "disposition")}


def write_csv(name: str, rows: list[dict], key: str, fields: list[str], old: dict[str, dict] | None = None) -> None:
  path = MANIFEST / name
  old = read_existing(path, key) if old is None else old
  table = name.removesuffix(".csv")
  present = {r[key] for r in rows}
  for r in rows:
    for col in RETAINED.get(table, ()):
      if col == "disposition" and table == "db_objects" and decided_disposition(r[key]):
        continue
      if r[key] in old and old[r[key]].get(col):
        r[col] = old[r[key]][col]
  # A row whose key is gone upstream (file deleted, object dropped) stays while a status overlay row holds it.
  rows = rows + [dict(r) for k, r in old.items() if k not in present and (table, k) in OVERLAY]
  for r in rows:
    prev = OVERLAY.get((table, r[key])) or old.get(r[key], {})
    for s in STATUS_FIELDS:
      r[s] = prev.get(s) or r.get(s) or ("replaced" if r.get("module") == "tooling" and s == "status" else ("todo" if s == "status" else ""))
  MANIFEST.mkdir(parents=True, exist_ok=True)
  with path.open("w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=fields + list(STATUS_FIELDS), extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    w.writerows(rows)


def read_psv(name: str, cols: list[str], schema: Path = SCHEMA) -> list[dict]:
  path = schema / name
  if not path.exists():
    return []
  out = []
  for line in path.read_text().splitlines():
    vals = line.split("|")
    out.append(dict(zip(cols, vals)))
  return out


INTEGRITY_RE = re.compile(r"(enforce|block|prevent|protect|immutab|guard|forbid|deny|reject|lock|retention|"
                          r"check_|validate|audit|balance|worm|append_only|no_delete|freeze|restrict|require)")


DECIDED_RE = re.compile(r"disposition=([a-z_]+)\b")


def decided_disposition(key: str) -> str | None:
  """The disposition a db_objects status note decides ("disposition=<d> <reason>"), which wins over any other."""
  m = DECIDED_RE.match(OVERLAY.get(("db_objects", key), {}).get("notes", ""))
  return m.group(1) if m else None


def classify_function(fn: dict, rpc_names: set[str], trigger_fns: set[str], policy_fns: set[str], cron_fns: set[str]) -> str:
  name = fn["name"]
  if name in cron_fns:
    return "python_job"
  if fn["is_trigger"] == "t":
    if name == "update_updated_at_column":
      return "sql_keep"
    return "sql_integrity" if INTEGRITY_RE.search(name) else "python_or_sql_review"
  if name in rpc_names:
    return "python_service"
  if name in policy_fns:
    return "drop_rls_helper"
  return "python_or_sql_review"


TEST_IMPORT_RE = re.compile(r"""(?:^import\s+(?!type\b)[^'"]*?from\s+|import\(\s*)['"]([^'"]+)['"]""", re.M)
TEST_MOCK_RE = re.compile(r"""vi\.mock\(\s*['"]([^'"]+)['"]""")


def test_imports(acc: Path, test_path: str, known: dict[str, str]) -> list[str]:
  """Source files a test imports (static or dynamic, not type-only), minus the ones it vi.mocks, in file order."""
  try:
    text = (acc / test_path).read_text(encoding="utf-8", errors="replace")
  except OSError:
    return []
  base = test_path.rsplit("/", 1)[0]

  def resolve(spec: str) -> str | None:
    if spec.startswith("@/"):
      stem = "src/" + spec[2:]
    elif spec.startswith("."):
      parts = base.split("/")
      for seg in spec.split("/"):
        if seg == "..":
          parts.pop()
        elif seg != ".":
          parts.append(seg)
      stem = "/".join(parts)
    else:
      return None
    for cand in (stem, stem + ".ts", stem + ".tsx", stem + "/index.ts", stem + "/index.tsx"):
      if cand in known:
        return cand
    return None

  mocked = {resolve(m) for m in TEST_MOCK_RE.findall(text)}
  out: list[str] = []
  for spec in TEST_IMPORT_RE.findall(text):
    path = resolve(spec)
    if path and path not in mocked and path not in out and "/__tests__/" not in path:
      out.append(path)
  return out


def test_rpc_callers(acc: Path, test_path: str, candidates: list[str]) -> list[str]:
  """Of `candidates`, the source files that call (.rpc('name')) a public.<name>(...) function the pg test calls."""
  try:
    text = (acc / test_path).read_text(encoding="utf-8", errors="replace")
  except OSError:
    return []
  names = set(re.findall(r"public\.([a-z_][a-z0-9_]*)\s*\(", text))
  out: list[str] = []
  for p in sorted(candidates):
    if "/__tests__/" in p:
      continue
    try:
      src = (acc / p).read_text(encoding="utf-8", errors="replace")
    except OSError:
      continue
    if any(f"rpc('{n}'" in src or f'rpc("{n}"' in src for n in names):
      out.append(p)
  return out


TABLE_KEYS = {"files": "path", "routes": "file", "pages": "file", "mcp_tools": "tool", "crons": "path", "events": "event",
              "tests": "file", "db_objects": "key", "i18n": "namespace", "env": "var", "npm_deps": "package",
              "chunks": "chunk", "stubs": "stub"}
CLOSED = ("done", "replaced", "dropped")
CHUNK_ID_RE = re.compile(r"^(?P<module>[a-z_]+)\.(?P<layer>[a-z]+)\.(?P<n>\d+)$")
TEST_KINDS = ("test", "pg_test", "tool_test")
LAYER_ORDER = {"api": 0, "script": 1, "package": 3, "web": 2, "knowledge": 4}


def chunk_rows_for(chunk_ids: list[str], members: dict[str, list[dict]], prev_chunks: dict[str, dict],
                   mod_by_id: dict[str, dict]) -> list[dict]:
  """Chunk rows describing the files each existing chunk has: a src chunk counts its source files, a tests chunk its
  test files (the tests that ride with a src chunk are not counted, as when the chunk was first cut)."""
  out = []
  for cid in chunk_ids:
    old = prev_chunks[cid]
    fs = [f for f in members.get(cid, []) if (f["kind"] in TEST_KINDS) == (old["layer"] == "tests")]
    fs.sort(key=lambda f: f["path"])
    out.append({"chunk": cid, "module": old["module"], "layer": old["layer"], "wave": mod_by_id.get(old["module"], {"wave": 9})["wave"],
                "files": len(fs), "lines": sum(int(f["lines"]) for f in fs),
                "first": fs[0]["path"] if fs else old["first"], "last": fs[-1]["path"] if fs else old["last"]})
  return out


def cut_chunks(module: str, layer: str, wave: int, fs: list[dict], start: int, size, key: str = "path") -> list[tuple[dict, list[dict]]]:
  """Cut `fs` (already ordered) into chunks of at most CHUNK_LINES by `size`, numbered from `start`."""
  out, cur, cur_lines, n = [], [], 0, start
  for f in fs + [None]:
    if cur and (f is None or cur_lines + size(f) > CHUNK_LINES):
      cid = f"{module}.{layer}.{n:02d}"
      out.append(({"chunk": cid, "module": module, "layer": layer, "wave": wave, "files": len(cur), "lines": cur_lines,
                   "first": cur[0][key], "last": cur[-1][key]}, cur))
      n, cur, cur_lines = n + 1, [], 0
    if f is not None:
      cur.append(f)
      cur_lines += size(f)
  return out


def main() -> int:
  pin = read_pin()
  ap = argparse.ArgumentParser()
  ap.add_argument("--accounted", default=str(tree(pin["head"])), help="the head tree (default: docs/port/PIN head)")
  ap.add_argument("--base-accounted", default=str(tree(pin["base"])), help="the base tree of --repin (default: PIN base)")
  ap.add_argument("--git", default=str(GIT_SOURCE), help="Accounted clone holding both pins, for --repin's git diff")
  ap.add_argument("--schema", default=str(SCHEMA), help="catalog directory (*.psv, rpc_calls.txt) of the head tree")
  ap.add_argument("--base-schema", default=str(SCHEMA / "base"), help="catalog directory of the base tree (--repin)")
  ap.add_argument("--base-schema-sql", help="accounted_public_schema.sql of the base tree, sizes the DB deltas (--repin)")
  ap.add_argument("--repin", action="store_true", help="move the status overlay from PIN base to PIN head (once)")
  ap.add_argument("--check", action="store_true")
  ap.add_argument("--require-done", action="store_true")
  args = ap.parse_args()
  acc = Path(args.accounted)
  schema = Path(args.schema)
  OVERLAY.update(load_overlay())
  mods = load_modules()
  mod_by_id = {m["id"]: m for m in mods}
  prev = {t: read_existing(MANIFEST / f"{t}.csv", k) for t, k in TABLE_KEYS.items()}

  change = None
  if args.repin:
    if pin.get("repinned") == pin["head"]:
      raise SystemExit(f"the manifest is already re-pinned to {pin['head']} (docs/port/PIN repinned=)")
    change = repin.git_changes(Path(args.git), pin["base"], pin["head"])
    editor = repin.Overlay(MANIFEST / "status")
    repin.apply_renames(change, prev, editor, pin)

  files, routes, pages, tools, events, tests = [], [], [], [], [], []
  lib_deps: dict[str, set[str]] = defaultdict(set)
  prev_files = prev["files"]
  for p in walk(acc):
    rel = p.relative_to(acc).as_posix()
    if rel.startswith(SKIP_PATH_PREFIXES):
      continue
    kind = kind_of(rel)
    text = None
    if p.suffix in {".ts", ".tsx", ".mts", ".mjs", ".js"}:
      text = p.read_text(errors="replace")
    lines = count_lines(p)
    if rel in prev_files:
      module, layer = prev_files[rel]["module"], prev_files[rel]["layer"]
    else:
      module = assign_path(mods, rel)
      layer = layer_of(kind, rel, text)
      if kind == "pg_test":
        module = assign_name(mods, Path(rel).name.split(".pg.test")[0].replace("-", "_"), "platform")
    files.append({"path": rel, "kind": kind, "layer": layer, "lines": lines, "module": module})
    if text:
      for dep in IMPORT_RE.findall(text):
        dep_mod = assign_path(mods, f"src/lib/{dep}")
        if dep_mod not in (module, "UNMAPPED"):
          lib_deps[module].add(dep_mod)
    if kind == "route" and text is not None:
      url = route_url(rel)
      routes.append({
        "url": url, "methods": " ".join(sorted(set(METHOD_RE.findall(text)))), "file": rel, "module": module,
        "public_v1": "yes" if url.startswith("/api/v1") else "",
        "auth": "cron" if "verifyCronSecret" in text else ("route_context" if "withRouteContext" in text else "custom"),
        "emits_events": "yes" if "eventBus.emit" in text or "ensureInitialized" in text else "",
        "lines": lines,
      })
    if kind in ("page", "layout") and rel.endswith("page.tsx"):
      pages.append({"url": route_url(rel), "file": rel, "module": module, "lines": lines})
    if text and kind not in TEST_KINDS:
      for t in sorted(set(MCP_TOOL_RE.findall(text))):
        tools.append({"tool": t, "file": rel, "module": assign_name(mods, t.removeprefix("gnubok_").removeprefix("accounted_"), module)})
    if rel == "src/lib/events/types.ts" and text:
      for e in sorted(set(EVENT_RE.findall(text))):
        events.append({"event": e, "module": assign_name(mods, e.split(".")[0], "events")})
    if kind in TEST_KINDS and text is not None:
      tests.append({"file": rel, "kind": kind, "module": module, "cases": len(TEST_CASE_RE.findall(text)), "lines": lines})

  # dedupe MCP tools defined in several files (aliases): keep first file, list the rest
  tool_rows: dict[str, dict] = {}
  for t in tools:
    if t["tool"] in tool_rows:
      tool_rows[t["tool"]]["also_in"] = (tool_rows[t["tool"]].get("also_in", "") + " " + t["file"]).strip()
    else:
      tool_rows[t["tool"]] = t

  vercel = json.loads((acc / "vercel.json").read_text())
  crons = []
  for c in vercel.get("crons", []):
    route_file = f"src/app{c['path']}/route.ts"
    crons.append({"path": c["path"], "schedule": c["schedule"], "module": assign_path(mods, route_file), "source": "vercel"})
  for j in read_psv("pg_cron.psv", ["name", "schedule", "command"], schema):
    crons.append({"path": j["command"], "schedule": j["schedule"], "module": assign_name(mods, j["name"].replace("-", "_"), "platform"), "source": "pg_cron"})

  # DB objects
  rpc_names = {l.split()[-1] for l in (schema / "rpc_calls.txt").read_text().splitlines()} if (schema / "rpc_calls.txt").exists() else set()
  fns = read_psv("functions.psv", ["name", "language", "security_definer", "is_trigger", "used_by", "uses_auth", "src_len", "md5"], schema)
  trigs = read_psv("triggers.psv", ["table", "trigger", "function", "md5"], schema)
  pols = read_psv("policies.psv", ["table", "policy", "cmd", "using", "md5"], schema)
  tables = read_psv("tables.psv", ["table", "columns", "seeded_rows", "md5", "seed_md5"], schema)
  cron_fns = {re.sub(r".*public\.([a-z0-9_]+)\(.*", r"\1", j["command"]) for j in read_psv("pg_cron.psv", ["name", "schedule", "command"], schema)}
  policy_fns = set()
  for p in pols:
    policy_fns.update(re.findall(r"([a-z_]+)\(", p.get("using", "")))
  trigger_fns = {t["function"] for t in trigs}
  db_rows = []
  for t in tables:
    db_rows.append({"key": f"table:{t['table']}", "type": "table", "name": t["table"], "module": assign_name(mods, t["table"], "platform"),
                    "disposition": "sqlalchemy_model" + ("+seed" if t.get("seeded_rows", "0") not in ("", "0") else ""), "detail": f"{t['columns']} cols"})
  for f in fns:
    disp = classify_function(f, rpc_names, trigger_fns, policy_fns, cron_fns)
    # Task 0.3c and the schema chunks settle a function with a "disposition=<d> <reason>" status note.
    disp = decided_disposition(f"function:{f['name']}") or disp
    db_rows.append({"key": f"function:{f['name']}", "type": "function", "name": f["name"], "module": assign_name(mods, f["name"], "platform"),
                    "disposition": disp, "detail": f"{f['language']} secdef={f['security_definer']} auth={f['uses_auth']} len={f['src_len']} triggers={f['used_by']}"})
  for t in trigs:
    db_rows.append({"key": f"trigger:{t['table']}.{t['trigger']}", "type": "trigger", "name": f"{t['table']}.{t['trigger']}",
                    "module": assign_name(mods, t["table"], "platform"), "disposition": "follows_function", "detail": t["function"]})
  for p in pols:
    db_rows.append({"key": f"policy:{p['table']}.{p['policy']}", "type": "policy", "name": f"{p['table']}.{p['policy']}",
                    "module": assign_name(mods, p["table"], "platform"), "disposition": "tenancy_scope_test", "detail": p["cmd"]})
  # An object keeps the module and disposition it had (RETAINED): applied now, the repin reads them. A status note's
  # decision wins over the retained disposition.
  for r in db_rows:
    old = prev["db_objects"].get(r["key"])
    if old:
      r["module"] = old["module"]
      if not decided_disposition(r["key"]):
        r["disposition"] = old["disposition"]

  # i18n namespaces
  msgs = []
  sv = json.loads((acc / "src/messages/sv.json").read_text())
  en = json.loads((acc / "src/messages/en.json").read_text())

  def count_keys(d) -> int:
    return sum(count_keys(v) if isinstance(v, dict) else 1 for v in d.values()) if isinstance(d, dict) else 1

  for ns in sorted(set(sv) | set(en)):
    msgs.append({"namespace": ns, "sv_keys": count_keys(sv.get(ns, {})), "en_keys": count_keys(en.get(ns, {})), "module": "web_shell"})

  envs = []
  for line in (acc / ".env.example").read_text().splitlines():
    m = re.match(r"^#?\s*([A-Z][A-Z0-9_]+)=", line)
    if m:
      envs.append({"var": m.group(1), "module": assign_name(mods, m.group(1).lower(), "platform")})
  envs = list({e["var"]: e for e in envs}.values())

  pkg = json.loads((acc / "package.json").read_text())
  deps = [{"package": n, "version": v, "dev": "", "module": "platform", "replacement": REPLACEMENTS.get(n, "")} for n, v in pkg.get("dependencies", {}).items()]
  deps += [{"package": n, "version": v, "dev": "yes", "module": "tooling", "replacement": "dev tooling: pytest/ruff/pyright on api, vitest/tsc/biome on web"} for n, v in pkg.get("devDependencies", {}).items()]

  # Chunks. A file with a files.csv row keeps its chunk, so a chunk id (the key of its status) always names the same
  # files. New files are cut per module+layer by directory order and size, numbered after the module+layer's highest
  # chunk; tests ride with their subject's chunk.
  def chunk_status(cid: str) -> str:
    return (OVERLAY.get(("chunks", cid)) or prev["chunks"].get(cid) or {}).get("status", "todo")

  max_n: dict[tuple[str, str], int] = defaultdict(int)
  for cid in list(prev["chunks"]) + [r.get("chunk", "") for r in prev_files.values()]:
    m = CHUNK_ID_RE.match(cid or "")
    if m:
      max_n[(m["module"], m["layer"])] = max(max_n[(m["module"], m["layer"])], int(m["n"]))
  file_chunk: dict[str, str] = {}
  new_src: dict[tuple[str, str], list[dict]] = defaultdict(list)
  for f in files:
    old = prev_files.get(f["path"])
    if old is not None:
      f["chunk"] = old["chunk"]
      if f["kind"] not in TEST_KINDS and f["module"] != "tooling":
        file_chunk[f["path"]] = old["chunk"]
    elif f["kind"] not in TEST_KINDS and f["module"] != "tooling":
      new_src[(f["module"], f["layer"])].append(f)
  new_chunks = []
  for (module, layer), fs in sorted(new_src.items(), key=lambda kv: (mod_by_id.get(kv[0][0], {"wave": 9})["wave"], kv[0][0], LAYER_ORDER.get(kv[0][1], 9))):
    fs.sort(key=lambda f: f["path"])
    for row, members in cut_chunks(module, layer, mod_by_id.get(module, {"wave": 9})["wave"], fs, max_n[(module, layer)] + 1, lambda f: int(f["lines"])):
      new_chunks.append(row)
      for c in members:
        c["chunk"] = row["chunk"]
        file_chunk[c["path"]] = row["chunk"]
  in_done_chunk: list[dict] = []
  # Rows held for the user (tools/repin.py HELD, empty since RULINGS 16) are in no chunk.
  unchunked = set(repin.HELD_FILES) if change is not None else set()
  for t in [f for f in files if f["kind"] in TEST_KINDS and "chunk" not in f]:
    if t["path"] in unchunked:
      t["chunk"] = ""
      continue
    subject = re.sub(r"/__tests__/.*$", "", t["path"])
    name = re.sub(r"\.(pg\.)?test\.tsx?$", "", t["path"].rsplit("/", 1)[-1])
    under = [p for p in file_chunk if p.startswith(subject + "/")]

    def stem(p: str) -> str:
      return p.rsplit("/", 1)[-1].rsplit(".", 1)[0]

    # Prefer the source file the test is named after: same stem directly in the subject dir, then the same stem
    # anywhere under it, then the longest stem the test name starts with (engine-commit.test.ts -> engine.ts),
    # and only then any file of the directory.
    direct = [p for p in under if "/" not in p[len(subject) + 1:] and stem(p) == name]
    nested = [p for p in under if stem(p) == name]
    prefixed = sorted((p for p in under if name.startswith(stem(p) + "-")), key=lambda p: -len(stem(p)))
    sibling = [p for p in file_chunk if p.rsplit(".", 1)[0] == t["path"].rsplit(".", 1)[0].removesuffix(".test").removesuffix(".pg")]
    # A test named after no file of its directory (gron-teknik-entries.test.ts) goes with the first file of that
    # directory it imports and does not vi.mock (EXECUTOR "tests layer": grep the TS imports). A pg test that
    # imports none goes with the file of that directory that calls, via .rpc(), a function the test calls.
    named = direct or nested or prefixed or sibling
    imported = [] if named else [p for p in test_imports(acc, t["path"], file_chunk) if p.startswith(subject + "/")]
    rpc_callers = [] if named or imported or t["kind"] != "pg_test" else test_rpc_callers(acc, t["path"], under)
    cands = named or imported or rpc_callers or under
    t["chunk"] = file_chunk[cands[0]] if cands else ""
    # A new test of a subject whose chunk is done belongs to the module's delta chunks (tools/repin.py).
    if t["chunk"] and chunk_status(t["chunk"]) in CLOSED:
      if change is None:
        raise SystemExit(f"{t['path']} is new and its subject's chunk {t['chunk']} is closed: the pin moved, run --repin")
      t["chunk"] = ""
      in_done_chunk.append(t)
      unchunked.add(t["path"])
  # Tests whose subject file could not be located get chunks of their own (layer "tests"), scheduled after the
  # module's other chunks, so nothing is left unscheduled. Tooling tests are replaced with the tooling.
  orphans: dict[str, list[dict]] = defaultdict(list)
  for t in files:
    if t["kind"] in TEST_KINDS and not t["chunk"] and t["path"] not in prev_files and t["path"] not in unchunked and t["module"] != "tooling":
      orphans[t["module"]].append(t)
  for module, ts in sorted(orphans.items()):
    ts.sort(key=lambda f: f["path"])
    for row, members in cut_chunks(module, "tests", mod_by_id.get(module, {"wave": 9})["wave"], ts, max_n[(module, "tests")] + 1, lambda f: int(f["lines"])):
      new_chunks.append(row)
      for c in members:
        c["chunk"] = row["chunk"]
  for t in files:
    if t["kind"] in TEST_KINDS and not t["chunk"] and t["path"] not in prev_files and t["path"] not in unchunked:
      t["chunk"] = f"{t['module']}.tests"

  if change is not None:
    rows = {"files": files, "routes": routes, "pages": pages, "mcp_tools": list(tool_rows.values()), "crons": crons, "events": events,
            "tests": tests, "db_objects": db_rows, "i18n": msgs, "env": envs, "npm_deps": deps}
    repin.repin(change, pin, prev, rows, editor, in_done_chunk, chunk_status, mod_by_id, Path(args.base_schema), schema,
                Path(args.base_schema_sql) if args.base_schema_sql else None, Path(args.base_accounted), acc)
    OVERLAY.clear()
    OVERLAY.update(load_overlay())

  # Delta and schema chunks are the frozen listing manifest/delta.csv (written by --repin).
  delta_rows = repin.read_delta(MANIFEST / "delta.csv")
  delta_chunks = repin.delta_chunk_rows(delta_rows, mod_by_id)
  retained_files = [dict(r) for k, r in prev_files.items() if k not in {f["path"] for f in files} and ("files", k) in OVERLAY]
  members: dict[str, list[dict]] = defaultdict(list)
  for f in files + retained_files:
    members[f.get("chunk", "")].append(f)
  file_chunk_ids = [c for c in prev["chunks"] if prev["chunks"][c]["layer"] not in ("delta", "schema")]
  chunks = chunk_rows_for(file_chunk_ids, members, prev["chunks"], mod_by_id) + new_chunks + delta_chunks

  write_csv("files.csv", files, "path", ["path", "kind", "layer", "lines", "module", "chunk"], prev["files"])
  write_csv("routes.csv", routes, "file", ["url", "methods", "file", "module", "public_v1", "auth", "emits_events", "lines"], prev["routes"])
  write_csv("pages.csv", pages, "file", ["url", "file", "module", "lines"], prev["pages"])
  write_csv("mcp_tools.csv", list(tool_rows.values()), "tool", ["tool", "file", "module", "also_in"], prev["mcp_tools"])
  write_csv("crons.csv", crons, "path", ["path", "schedule", "module", "source"], prev["crons"])
  write_csv("events.csv", events, "event", ["event", "module"], prev["events"])
  write_csv("tests.csv", tests, "file", ["file", "kind", "module", "cases", "lines"], prev["tests"])
  write_csv("db_objects.csv", db_rows, "key", ["key", "type", "name", "module", "disposition", "detail"], prev["db_objects"])
  write_csv("i18n.csv", msgs, "namespace", ["namespace", "sv_keys", "en_keys", "module"], prev["i18n"])
  write_csv("env.csv", envs, "var", ["var", "module"], prev["env"])
  write_csv("npm_deps.csv", deps, "package", ["package", "version", "dev", "module", "replacement"], prev["npm_deps"])
  write_csv("chunks.csv", chunks, "chunk", ["chunk", "module", "layer", "wave", "files", "lines", "first", "last"], prev["chunks"])

  # module dependency report (lib imports) and briefs
  BRIEFS.mkdir(parents=True, exist_ok=True)
  dep_rows = []
  for m in mods:
    for d in sorted(lib_deps.get(m["id"], ())):
      dwave = mod_by_id.get(d, {"wave": 9})["wave"]
      dep_rows.append({"module": m["id"], "depends_on": d, "wave": m["wave"], "dep_wave": dwave,
                       "direction": "forward_ref" if dwave > m["wave"] else "ok"})
  with (MANIFEST / "module_deps.csv").open("w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=["module", "depends_on", "wave", "dep_wave", "direction"], lineterminator="\n")
    w.writeheader()
    w.writerows(dep_rows)

  by_mod = defaultdict(lambda: defaultdict(list))
  for name, rows in (("files", files), ("routes", routes), ("pages", pages), ("mcp_tools", list(tool_rows.values())),
                     ("crons", crons), ("events", events), ("tests", tests), ("db_objects", db_rows), ("chunks", chunks)):
    for r in rows:
      by_mod[r["module"]][name].append(r)
  for m in mods:
    b = by_mod[m["id"]]
    src_lines = sum(int(f["lines"]) for f in b["files"] if f["kind"] not in ("test", "pg_test", "tool_test"))
    test_cases = sum(int(t["cases"]) for t in b["tests"])
    fwd = [d["depends_on"] for d in dep_rows if d["module"] == m["id"] and d["direction"] == "forward_ref"]
    out = [f"# Module `{m['id']}` (wave {m['wave']})", "", "Generated by `docs/port/tools/inventory.py`; do not edit by hand.", "",
           m["summary"], "",
           f"- Target API packages: {', '.join('`api/' + a + '/`' for a in m.get('api', [])) or 'n/a'}",
           f"- Source: {len(b['files'])} files, {src_lines} non-test lines, {len(b['tests'])} test files ({test_cases} cases)",
           f"- Routes: {len(b['routes'])} | Pages: {len(b['pages'])} | MCP tools: {len(b['mcp_tools'])} | Crons: {len(b['crons'])} | Events: {len(b['events'])}",
           f"- DB: " + ", ".join(f"{k}={v}" for k, v in sorted(_count(b['db_objects'], 'type').items())),
           f"- Depends on (lib imports): {', '.join(sorted(lib_deps.get(m['id'], ()))) or 'none'}",
           f"- Forward references (dep in a later wave, stub its interface): {', '.join(fwd) or 'none'}", "",
           "## Chunks", "", "| chunk | layer | files | lines | first .. last |", "|---|---|---|---|---|"]
    out += [f"| {c['chunk']} | {c['layer']} | {c['files']} | {c['lines']} | `{c['first']}` .. `{c['last']}` |" for c in b["chunks"]]
    if b["db_objects"]:
      out += ["", "## DB objects by disposition", ""]
      for disp, n in sorted(_count(b["db_objects"], "disposition").items()):
        out.append(f"- {disp}: {n}")
    out += ["", "Full row lists: filter `docs/port/manifest/*.csv` on `module == " + m["id"] + "`.", ""]
    (BRIEFS / f"{m['id']}.md").write_text("\n".join(out))

  stubs = []
  for f in sorted((MANIFEST / "stubs").glob("*.csv")):
    with f.open() as fh:
      for r in csv.DictReader(fh):
        # An unquoted comma in a field spills into an unnamed extra column, which DictReader keys under None and the
        # merged stubs.csv then drops: refuse it so the row's text is never silently truncated.
        if None in r:
          raise SystemExit(f"{f.relative_to(PORT)}: row {r.get('stub')!r} has more columns than the header (quote fields that contain a comma)")
        stubs.append(dict(r))
  for r in stubs:
    r["module"] = r.get("owner_module", "UNMAPPED")
  write_csv("stubs.csv", stubs, "stub", ["stub", "owner_module", "needed_by_chunk", "ts_source"], prev["stubs"])

  all_rows = files + routes + pages + list(tool_rows.values()) + crons + events + tests + db_rows
  unmapped = [r for r in all_rows if r.get("module") == "UNMAPPED"]
  print(f"files={len(files)} routes={len(routes)} pages={len(pages)} mcp_tools={len(tool_rows)} crons={len(crons)} "
        f"events={len(events)} tests={len(tests)} db_objects={len(db_rows)} chunks={len(chunks)} unmapped={len(unmapped)}")
  for r in unmapped[:50]:
    print("UNMAPPED", r.get("path") or r.get("file") or r.get("tool") or r.get("key") or r)
  if args.check and unmapped:
    return 1
  if args.check:
    duplicates = overlay_duplicates()
    for (table, key), owners in sorted(duplicates.items()):
      print(f"status key {table},{key} appears in more than one status file: {', '.join(owners)}")
    if duplicates:
      return 1
  if args.require_done:
    pending = [r for name in ("files", "routes", "pages", "mcp_tools", "crons", "events", "tests", "db_objects", "stubs", "chunks")
               for r in csv.DictReader((MANIFEST / f"{name}.csv").open()) if r["status"] not in CLOSED]
    print(f"not done: {len(pending)}")
    return 1 if pending else 0
  return 0


def _count(rows, key):
  c = defaultdict(int)
  for r in rows:
    c[r[key]] += 1
  return c


if __name__ == "__main__":
  sys.exit(main())
