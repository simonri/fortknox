#!/usr/bin/env python3
"""Generate the Accounted -> Fortknox coverage manifest.

Usage:
  python3 docs/port/tools/inventory.py --accounted /home/simon/.cache/fortknox/accounted-src [--check]

Reads the Accounted checkout and docs/port/schema/*.psv (DB objects dumped from a full migration
replay, see docs/port/schema/README.md), assigns every item to a module from docs/port/modules.toml
and writes docs/port/manifest/*.csv plus docs/port/modules/<id>.md briefs.

Status columns are preserved across regenerations: a row keeps its status/notes if its key still
exists. --check exits non-zero if any row is UNMAPPED (or, with --require-done, not done).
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


def write_csv(name: str, rows: list[dict], key: str, fields: list[str]) -> None:
  path = MANIFEST / name
  old = read_existing(path, key)
  table = name.removesuffix(".csv")
  for r in rows:
    prev = OVERLAY.get((table, r[key])) or old.get(r[key], {})
    for s in STATUS_FIELDS:
      r[s] = prev.get(s) or r.get(s) or ("replaced" if r.get("module") == "tooling" and s == "status" else ("todo" if s == "status" else ""))
  MANIFEST.mkdir(parents=True, exist_ok=True)
  with path.open("w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=fields + list(STATUS_FIELDS), extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    w.writerows(rows)


def read_psv(name: str, cols: list[str]) -> list[dict]:
  path = SCHEMA / name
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


def main() -> int:
  ap = argparse.ArgumentParser()
  ap.add_argument("--accounted", default="/home/simon/.cache/fortknox/accounted-src")
  ap.add_argument("--check", action="store_true")
  ap.add_argument("--require-done", action="store_true")
  args = ap.parse_args()
  acc = Path(args.accounted)
  OVERLAY.update(load_overlay())
  mods = load_modules()
  mod_by_id = {m["id"]: m for m in mods}

  files, routes, pages, tools, events, tests = [], [], [], [], [], []
  lib_deps: dict[str, set[str]] = defaultdict(set)
  for p in walk(acc):
    rel = p.relative_to(acc).as_posix()
    if rel.startswith(SKIP_PATH_PREFIXES):
      continue
    module = assign_path(mods, rel)
    kind = kind_of(rel)
    text = None
    if p.suffix in {".ts", ".tsx", ".mts", ".mjs", ".js"}:
      text = p.read_text(errors="replace")
    lines = count_lines(p)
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
    if text and kind not in ("test", "pg_test", "tool_test"):
      for t in sorted(set(MCP_TOOL_RE.findall(text))):
        tools.append({"tool": t, "file": rel, "module": assign_name(mods, t.removeprefix("gnubok_").removeprefix("accounted_"), module)})
    if rel == "src/lib/events/types.ts" and text:
      for e in sorted(set(EVENT_RE.findall(text))):
        events.append({"event": e, "module": assign_name(mods, e.split(".")[0], "events")})
    if kind in ("test", "pg_test", "tool_test") and text is not None:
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
  for j in read_psv("pg_cron.psv", ["name", "schedule", "command"]):
    crons.append({"path": j["command"], "schedule": j["schedule"], "module": assign_name(mods, j["name"].replace("-", "_"), "platform"), "source": "pg_cron"})

  # DB objects
  rpc_names = {l.split()[-1] for l in (SCHEMA / "rpc_calls.txt").read_text().splitlines()} if (SCHEMA / "rpc_calls.txt").exists() else set()
  fns = read_psv("functions.psv", ["name", "language", "security_definer", "is_trigger", "used_by", "uses_auth", "src_len"])
  trigs = read_psv("triggers.psv", ["table", "trigger", "function"])
  pols = read_psv("policies.psv", ["table", "policy", "cmd", "using"])
  tables = read_psv("tables.psv", ["table", "columns", "seeded_rows"])
  cron_fns = {re.sub(r".*public\.([a-z0-9_]+)\(.*", r"\1", j["command"]) for j in read_psv("pg_cron.psv", ["name", "schedule", "command"])}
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
    # Task 0.3c settles a python_or_sql_review function with a "disposition=<d> <reason>" status note.
    decided = DECIDED_RE.match(OVERLAY.get(("db_objects", f"function:{f['name']}"), {}).get("notes", ""))
    if disp == "python_or_sql_review" and decided:
      disp = decided.group(1)
    db_rows.append({"key": f"function:{f['name']}", "type": "function", "name": f["name"], "module": assign_name(mods, f["name"], "platform"),
                    "disposition": disp, "detail": f"{f['language']} secdef={f['security_definer']} auth={f['uses_auth']} len={f['src_len']} triggers={f['used_by']}"})
  for t in trigs:
    db_rows.append({"key": f"trigger:{t['table']}.{t['trigger']}", "type": "trigger", "name": f"{t['table']}.{t['trigger']}",
                    "module": assign_name(mods, t["table"], "platform"), "disposition": "follows_function", "detail": t["function"]})
  for p in pols:
    db_rows.append({"key": f"policy:{p['table']}.{p['policy']}", "type": "policy", "name": f"{p['table']}.{p['policy']}",
                    "module": assign_name(mods, p["table"], "platform"), "disposition": "tenancy_scope_test", "detail": p["cmd"]})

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

  # chunks: per module+layer, group files by directory, cap by lines; tests ride with their subject dir
  src_files = [f for f in files if f["kind"] not in ("test", "pg_test", "tool_test") and f["module"] not in ("tooling",)]
  groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
  for f in src_files:
    groups[(f["module"], f["layer"])].append(f)
  layer_order = {"api": 0, "script": 1, "package": 3, "web": 2, "knowledge": 4}
  chunks, file_chunk = [], {}
  for (module, layer), fs in sorted(groups.items(), key=lambda kv: (mod_by_id.get(kv[0][0], {"wave": 9})["wave"], kv[0][0], layer_order.get(kv[0][1], 9))):
    fs.sort(key=lambda f: f["path"])
    cur, cur_lines, n = [], 0, 1

    def flush():
      nonlocal cur, cur_lines, n
      if cur:
        cid = f"{module}.{layer}.{n:02d}"
        chunks.append({"chunk": cid, "module": module, "layer": layer, "wave": mod_by_id.get(module, {"wave": 9})["wave"],
                       "files": len(cur), "lines": cur_lines, "first": cur[0]["path"], "last": cur[-1]["path"]})
        for c in cur:
          file_chunk[c["path"]] = cid
        n += 1
        cur, cur_lines = [], 0

    for f in fs:
      if cur and cur_lines + f["lines"] > CHUNK_LINES:
        flush()
      cur.append(f)
      cur_lines += f["lines"]
    flush()
  for f in files:
    f["chunk"] = file_chunk.get(f["path"], "")
  for t in [f for f in files if f["kind"] in ("test", "pg_test", "tool_test")]:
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
  # Tests whose subject file could not be located get chunks of their own (layer "tests"), scheduled after the
  # module's other chunks, so nothing is left unscheduled. Tooling tests are replaced with the tooling.
  orphans: dict[str, list[dict]] = defaultdict(list)
  for t in files:
    if t["kind"] in ("test", "pg_test", "tool_test") and not t["chunk"] and t["module"] != "tooling":
      orphans[t["module"]].append(t)
  for module, ts in sorted(orphans.items()):
    ts.sort(key=lambda f: f["path"])
    n, cur, cur_lines = 1, [], 0
    for i, t in enumerate(ts + [None]):
      if t is None or (cur and cur_lines + int(t["lines"]) > CHUNK_LINES):
        cid = f"{module}.tests.{n:02d}"
        chunks.append({"chunk": cid, "module": module, "layer": "tests", "wave": mod_by_id.get(module, {"wave": 9})["wave"],
                       "files": len(cur), "lines": cur_lines, "first": cur[0]["path"], "last": cur[-1]["path"]})
        for c in cur:
          c["chunk"] = cid
        n, cur, cur_lines = n + 1, [], 0
      if t is not None:
        cur.append(t)
        cur_lines += int(t["lines"])
  for t in files:
    if t["kind"] in ("test", "pg_test", "tool_test") and not t["chunk"]:
      t["chunk"] = f"{t['module']}.tests"

  write_csv("files.csv", files, "path", ["path", "kind", "layer", "lines", "module", "chunk"])
  write_csv("routes.csv", routes, "file", ["url", "methods", "file", "module", "public_v1", "auth", "emits_events", "lines"])
  write_csv("pages.csv", pages, "file", ["url", "file", "module", "lines"])
  write_csv("mcp_tools.csv", list(tool_rows.values()), "tool", ["tool", "file", "module", "also_in"])
  write_csv("crons.csv", crons, "path", ["path", "schedule", "module", "source"])
  write_csv("events.csv", events, "event", ["event", "module"])
  write_csv("tests.csv", tests, "file", ["file", "kind", "module", "cases", "lines"])
  write_csv("db_objects.csv", db_rows, "key", ["key", "type", "name", "module", "disposition", "detail"])
  write_csv("i18n.csv", msgs, "namespace", ["namespace", "sv_keys", "en_keys", "module"])
  write_csv("env.csv", envs, "var", ["var", "module"])
  write_csv("npm_deps.csv", deps, "package", ["package", "version", "dev", "module", "replacement"])
  write_csv("chunks.csv", chunks, "chunk", ["chunk", "module", "layer", "wave", "files", "lines", "first", "last"])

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
  write_csv("stubs.csv", stubs, "stub", ["stub", "owner_module", "needed_by_chunk", "ts_source"])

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
               for r in csv.DictReader((MANIFEST / f"{name}.csv").open()) if r["status"] not in ("done", "replaced", "dropped")]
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
