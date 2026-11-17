"""The konteringspaket (pack) contract, the loader and the system-template sync (port of src/lib/packs/schema.ts,
load.ts and sync.ts; the enums were ported early by bookkeeping.api.03 into packs_schema.py).

A pack is one reusable bookkeeping pattern, as data: the accounts it touches, which side each lands on, and how a
total amount is split across them. Pure data forever, never executable code or DDL. The 26 system templates are
seeded from `packs/*.yaml` rather than from a frozen migration.

The line model (applyTemplate in template_library.py): a `vat` line carries `vat_rate` and never `ratio`; `business`
and `settlement` lines carry `ratio` and never `vat_rate`. The split is enforced, because a `vat` line with a `ratio`
silently computes the wrong amount.

YAML: js-yaml 4 read the files; PyYAML's safe_load reads them here (npm_deps: js-yaml -> pyyaml). The two differ
only on YAML 1.1 scalars (yes/no/on/off, sexagesimal and octal numbers), which no pack uses: strings are quoted.
"""

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.packs_schema import PACK_CATEGORIES as PACK_CATEGORIES
from api.bookkeeping.packs_schema import PACK_ENTITY_TYPES as PACK_ENTITY_TYPES
from api.bookkeeping.packs_schema import PACK_LINE_TYPES as PACK_LINE_TYPES
from api.bookkeeping.packs_schema import PackCategory, PackEntityType, PackLineType
from api.common.invariants.zod import AccountNumberSchema
from api.common.logger import create_logger
from api.common.zod import OMIT, RefineCtx, ZInt, ZNumber, ZodModel, ZString, compile_js_regex, gt, gte, lte, max_len, min_len, regex, safe_parse, zod_refine

log = create_logger("packs-sync")

# Slug: lowercase kebab-case. The public lookup key (filename, docs URL, the assistant's name for a pack): renaming
# one breaks every reference, so it is an identifier, not a label.
PACK_SLUG_RE = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
_PACK_SLUG = compile_js_regex(PACK_SLUG_RE)


def is_pack_slug(value: str) -> bool:
  """PACK_SLUG_RE.test(value)."""
  return _PACK_SLUG.search(value) is not None


class PackLineSchema(ZodModel):
  """One line of a pack. `.strict()`: an unknown key is refused."""

  model_config = {"extra": "forbid"}

  # The same BAS account rule the API, the MCP surface and the SIE importer use.
  account: AccountNumberSchema
  label: Annotated[ZString, min_len(1), max_len(200)]
  side: Literal["debit", "credit"]
  type: PackLineType
  ratio: Annotated[ZNumber, gte(0), lte(10)] = OMIT
  vat_rate: Annotated[ZNumber, gte(0), lte(1)] = OMIT

  @zod_refine
  def _split(self) -> "PackLineSchema":
    ctx = RefineCtx()
    if self.type == "vat":
      if self.vat_rate is None:
        ctx.add("a vat line must carry vat_rate", ["vat_rate"])
      if self.ratio is not None:
        ctx.add("a vat line must not carry ratio: its amount comes from vat_rate", ["ratio"])
    else:
      if self.ratio is None:
        ctx.add(f"a {self.type} line must carry ratio", ["ratio"])
      if self.vat_rate is not None:
        ctx.add(f"a {self.type} line must not carry vat_rate", ["vat_rate"])
    ctx.done()
    return self


class PackMetaSchema(ZodModel):
  model_config = {"extra": "forbid"}

  slug: Annotated[ZString, regex(PACK_SLUG_RE, "slug must be lowercase kebab-case")]
  # Single source of truth for display order, unique across the catalogue (the gallery and the docs sort on it).
  order: Annotated[ZInt, gt(0)]
  name: Annotated[ZString, min_len(1), max_len(200)]
  description: Annotated[ZString, max_len(2000)] = ""
  # Optional Swedish note on the statutory rule behind the pattern; stays Swedish in both locales.
  legal_note: Annotated[ZString, max_len(2000)] = OMIT
  category: PackCategory
  entity_type: PackEntityType = "all"


class PackSchema(ZodModel):
  model_config = {"extra": "forbid"}

  meta: PackMetaSchema
  # Two lines is the minimum that can balance.
  lines: Annotated[list[PackLineSchema], min_len(2), max_len(50)]


Pack = PackSchema

# Repo-root-relative home of the pack catalogue.
PACKS_DIR = "packs"


@dataclass(frozen=True, slots=True)
class LoadedPack:
  # Filename without extension. Must equal pack.meta.slug.
  file_slug: str
  # Repo-relative path, for error messages.
  file: str
  pack: PackSchema


@dataclass(frozen=True, slots=True)
class PackLoadError:
  file: str
  message: str


@dataclass(frozen=True, slots=True)
class PackLoadResult:
  packs: list[LoadedPack]
  errors: list[PackLoadError]


def default_root() -> Path:
  """The directory holding `packs/`: process.cwd() in the TS (the repo root under Next). The API's working directory
  is services/api, so the repo root is found by walking up from this file to the first directory with `packs/`;
  FORTKNOX_PACKS_ROOT overrides it (a container that bundles the catalogue elsewhere)."""
  override = os.environ.get("FORTKNOX_PACKS_ROOT")
  if override:
    return Path(override)
  here = Path(__file__).resolve()
  for parent in here.parents:
    if (parent / PACKS_DIR).is_dir():
      return parent
  return Path.cwd()


def list_pack_files(root: Path | str | None = None) -> list[Path]:
  """Pack files (`*.yaml`) in the catalogue, sorted by filename."""
  directory = Path(root if root is not None else default_root()) / PACKS_DIR
  if not directory.exists():
    return []
  # JS .sort() on the names: UTF-16 code unit order, which is code point order for the BMP names packs use.
  return [directory / name for name in sorted(n for n in os.listdir(directory) if n.endswith(".yaml"))]


def load_packs(root: Path | str | None = None) -> PackLoadResult:
  """Load and schema-validate every pack. Collects errors rather than throwing on the first one. Structural
  validation only: the cross-file and semantic rules (unique slug and order, accounts in BAS, balance) are
  api.bookkeeping.pack_validation's CI gate (`api.cli bookkeeping validate-packs`)."""
  base = Path(root if root is not None else default_root())
  packs: list[LoadedPack] = []
  errors: list[PackLoadError] = []
  for path in list_pack_files(base):
    file = path.relative_to(base).as_posix()
    file_slug = path.name[: -len(".yaml")]
    try:
      raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError) as e:
      errors.append(PackLoadError(file, f"YAML parse failed: {e}"))
      continue
    parsed = safe_parse(PackSchema, raw)
    if not parsed.success or parsed.data is None:
      for issue in parsed.error.issues if parsed.error else []:
        where = ".".join(str(p) for p in issue.path) if issue.path else "(root)"
        errors.append(PackLoadError(file, f"{where}: {issue.message}"))
      continue
    packs.append(LoadedPack(file_slug=file_slug, file=file, pack=parsed.data))
  return PackLoadResult(packs=packs, errors=errors)


def sort_packs(packs: list[LoadedPack]) -> list[LoadedPack]:
  """Packs in display order: meta.order, ties by slug (the validator rejects duplicate orders, so a tie means the
  catalogue is already invalid). Slugs are ASCII kebab-case, where localeCompare is code point order."""
  return sorted(packs, key=lambda p: (p.pack.meta.order, p.pack.meta.slug))


def _js_number(value: float) -> float | int:
  """A number as JSON.stringify writes it: 1.0 is 1."""
  return int(value) if isinstance(value, float) and value.is_integer() else value


def pack_to_library_row(pack: PackSchema) -> dict[str, Any]:
  """The row the `booking_template_library` table stores for a pack. Line keys in the schema's declaration order
  (jsonb does not keep key order anyway, so equality is by value)."""
  lines: list[dict[str, Any]] = []
  for line in pack.lines:
    row: dict[str, Any] = {"account": line.account, "label": line.label, "side": line.side, "type": line.type}
    if line.ratio is not None:
      row["ratio"] = _js_number(line.ratio)
    if line.vat_rate is not None:
      row["vat_rate"] = _js_number(line.vat_rate)
    lines.append(row)
  return {
    "name": pack.meta.name,
    "description": pack.meta.description,
    "category": pack.meta.category,
    "entity_type": pack.meta.entity_type,
    "is_system": True,
    "lines": lines,
  }


@dataclass(slots=True)
class PackSyncResult:
  """src/lib/packs/sync.ts PackSyncResult: slugs per outcome; non-empty `errors` means nothing was written."""

  inserted: list[str] = field(default_factory=list)
  updated: list[str] = field(default_factory=list)
  unchanged: list[str] = field(default_factory=list)
  retired: list[str] = field(default_factory=list)
  errors: list[str] = field(default_factory=list)
  dry_run: bool = False


def _plain(value: Any) -> Any:
  """A jsonb value as JSON.parse gave it to the TS: every number a double."""
  if isinstance(value, bool) or value is None or isinstance(value, str):
    return value
  if isinstance(value, int | float):
    return float(value)
  if isinstance(value, list):
    return [_plain(v) for v in value]
  if isinstance(value, dict):
    return {k: _plain(v) for k, v in value.items()}
  return float(value)


def _normalise_lines(lines: Any) -> list[dict[str, Any]]:
  if not isinstance(lines, list):
    return []
  return [dict(sorted(_plain(line).items())) if isinstance(line, dict) else line for line in lines]


def _row_matches_pack(row: dict[str, Any], pack: PackSchema) -> bool:
  """Value-compare a pack against the row it maps to (jsonb round-trips as parsed JSON: by value, not key order)."""
  desired = pack_to_library_row(pack)
  return (
    row["is_active"] is True
    and row["name"] == desired["name"]
    and row["description"] == desired["description"]
    and row["category"] == desired["category"]
    and row["entity_type"] == desired["entity_type"]
    and _normalise_lines(row["lines"]) == _normalise_lines(desired["lines"])
  )


def _jsonb(value: Any) -> str:
  return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


async def sync_system_packs(session: AsyncSession, *, dry_run: bool = False, root: Path | str | None = None) -> PackSyncResult:
  """Reconcile the system booking templates with `packs/*.yaml`. The packs are the source of truth, the table the
  query surface. Upserts on pack_slug (booking_template_usage.template_id is ON DELETE CASCADE, so a name match would
  wipe usage history on a corrected label); a pack gone from the catalogue retires its row (is_active false) instead
  of deleting it; a broken or empty catalogue writes nothing at all. Idempotent: a matching database writes nothing."""
  result = PackSyncResult(dry_run=dry_run)
  loaded = load_packs(root)
  if loaded.errors:
    result.errors = [f"{e.file}: {e.message}" for e in loaded.errors]
    log.error("pack catalogue invalid, refusing to sync", None, {"errorCount": len(loaded.errors)})
    return result
  if not loaded.packs:
    # An empty catalogue is far more likely a broken deploy (packs/ not bundled) than intent.
    result.errors.append("no packs found: refusing to retire every system template")
    return result

  rows = (
    (
      await session.execute(
        text("""
          SELECT id::text AS id, pack_slug, name, description, category, entity_type, lines, is_active
            FROM booking_template_library WHERE is_system = true
        """)
      )
    )
    .mappings()
    .all()
  )
  existing: dict[str, dict[str, Any]] = {}
  for row in rows:
    if row["pack_slug"]:
      existing[row["pack_slug"]] = dict(row)

  for p in loaded.packs:
    slug = p.pack.meta.slug
    row = existing.get(slug)
    desired = pack_to_library_row(p.pack)
    if row is None:
      result.inserted.append(slug)
      if not dry_run:
        await session.execute(
          text("""
            INSERT INTO booking_template_library (name, description, category, entity_type, is_system, lines, pack_slug, is_active)
            VALUES (:name, :description, :category, :entity_type, true, CAST(:lines AS jsonb), :slug, true)
          """),
          {**{k: desired[k] for k in ("name", "description", "category", "entity_type")}, "lines": _jsonb(desired["lines"]), "slug": slug},
        )
      continue
    if _row_matches_pack(row, p.pack):
      result.unchanged.append(slug)
      continue
    result.updated.append(slug)
    if not dry_run:
      await session.execute(
        text("""
          UPDATE booking_template_library
             SET name = :name, description = :description, category = :category, entity_type = :entity_type,
                 lines = CAST(:lines AS jsonb), is_active = true
           WHERE id = CAST(:id AS uuid)
        """),
        {**{k: desired[k] for k in ("name", "description", "category", "entity_type")}, "lines": _jsonb(desired["lines"]), "id": row["id"]},
      )

  pack_slugs = {p.pack.meta.slug for p in loaded.packs}
  for slug, row in existing.items():
    if slug in pack_slugs or not row["is_active"]:
      continue
    result.retired.append(slug)
    if not dry_run:
      await session.execute(text("UPDATE booking_template_library SET is_active = false WHERE id = CAST(:id AS uuid)"), {"id": row["id"]})

  log.info(
    "pack sync complete",
    {
      "dryRun": dry_run,
      "inserted": len(result.inserted),
      "updated": len(result.updated),
      "unchanged": len(result.unchanged),
      "retired": len(result.retired),
    },
  )
  return result
