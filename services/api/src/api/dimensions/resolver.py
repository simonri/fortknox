"""Dimension resolver: the single place line dimensions are normalized (port of
src/lib/bookkeeping/dimension-resolver.ts).

Storage model: journal_entry_lines.dimensions is a JSONB map keyed by SIE dimension number ({"1": "KS01", "6": "P001"})
and is the single source of truth. The cost_center/project columns are GENERATED ALWAYS from keys '1'/'6': writers
set only the bag; writing the mirror columns explicitly errors at the database.

A line here is any mapping with the optional keys `dimensions`, `cost_center` and `project` (DimensionAliasInput).
The bag is iterated in the order JS enumerates an object's keys (array-index keys ascending first, then the others in
insertion order), so a clear through a leading-zero key ('01': '') lands after the '1' it clears, as in the TS.
"""

from collections.abc import Iterable, Mapping
from typing import Annotated, Any, TypedDict
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_json import js_key_order, js_number, js_stringify, js_to_number
from api.common.zod import ZString, js_trim, max_len, min_len, regex, safe_parse
from api.dimensions.errors import DimensionValidationError, DimensionValidationIssue

DIM_COST_CENTER = "1"
"""SIE dimension number with the first-class cost_center mirror column."""
DIM_PROJECT = "6"
"""SIE dimension number with the first-class project mirror column."""

type LineDimensions = dict[str, str]

# THE schema for a dimensions bag ({sie_dim_no: object_code}): the single source of truth for its constraints. The API
# layer (CreateJournalEntryLineSchema) and the staged pending-operations path (coerce_dimensions_bag) both use it, so
# the two validation layers cannot drift. Keys are canonical SIE dimension numbers (no leading zeros); values must
# not contain characters that break SIE field framing. z.record(key, value).
type DimensionKeySchema = Annotated[ZString, regex(r"^[1-9]\d*$", "Dimensionsnyckel måste vara ett SIE-dimensionsnummer")]
type DimensionCodeSchema = Annotated[ZString, min_len(1), max_len(40), regex(r'^[^"{}]+$', 'Dimensionskod får inte innehålla ", { eller }')]
type DimensionsBagSchema = dict[DimensionKeySchema, DimensionCodeSchema]


class DimensionAliasInput(TypedDict, total=False):
  dimensions: LineDimensions | None
  cost_center: str | None
  project: str | None


def _is_digits(key: str) -> bool:
  """/^\\d+$/ (ASCII digits, no u flag)."""
  return key != "" and all("0" <= ch <= "9" for ch in key)


def _js_ordered(bag: Mapping[str, Any]) -> dict[str, Any]:
  """The bag as a dict in the order JS enumerates the same object's keys."""
  return {key: bag[key] for key in js_key_order(dict(bag))}


def normalize_line_dimensions(line: Mapping[str, Any]) -> LineDimensions:
  """Merge the explicit `dimensions` bag with the deprecated cost_center/project aliases into one canonical map. The
  explicit bag wins per key; aliases only fill keys the bag does not set. Empty/blank values and non-numeric keys are
  dropped so the stored map never carries junk entries."""
  out: dict[str, str] = {}

  cost_center = line.get("cost_center")
  cost_center = js_trim(cost_center) if cost_center is not None else None
  if cost_center:
    out[DIM_COST_CENTER] = cost_center
  project = line.get("project")
  project = js_trim(project) if project is not None else None
  if project:
    out[DIM_PROJECT] = project

  dimensions = line.get("dimensions")
  if dimensions:
    for key, value in _js_ordered(dimensions).items():
      if not _is_digits(key) or js_to_number(key) < 1:
        continue
      # Canonical numeric form: '01' and '1' must land on the same key, or the generated mirror misses the value and
      # reports split it.
      dim_no = js_number(js_to_number(key))
      trimmed = js_trim(value) if isinstance(value, str) else ""
      if not trimmed:
        # An explicit empty string in the bag means "clear this dimension": it also overrides a non-empty alias.
        out.pop(dim_no, None)
        continue
      out[dim_no] = trimmed

  return _js_ordered(out)


def coerce_dimensions_bag(raw: Any) -> LineDimensions | None:
  """Boundary validator for an untyped dimensions bag (staged pending-operation params, tool payloads), through
  DimensionsBagSchema (the exact schema the API layer uses). Whole-bag semantics: a bag with ANY invalid entry is
  rejected (None) rather than partially salvaged. Interior normalization stays permissive on charset by design (it
  must preserve legacy DB values verbatim on reversal/correction); this function is the input gate."""
  if raw is None:
    return None
  parsed = safe_parse(DimensionsBagSchema, raw)
  if not parsed.success:
    return None
  dims = normalize_line_dimensions({"dimensions": parsed.data})
  return dims if dims else None


def merge_dimension_bags(base: Mapping[str, Any] | None = None, override: Mapping[str, Any] | None = None) -> LineDimensions | None:
  """Merge a line/item-level bag over a document-level default (invoice default_dimensions under item.dimensions). The
  override wins per key; an explicit empty-string override clears the key (normalize_line_dimensions does the final
  cleanup). None when the merged bag is empty, so callers can assign it to an optional field without writing {}."""
  if base is None and override is None:
    return None
  merged = normalize_line_dimensions({"dimensions": {**_js_ordered(base or {}), **_js_ordered(override or {})}})
  return merged if merged else None


def _utf16_key(value: str) -> bytes:
  return value.encode("utf-16-be", "surrogatepass")


def dimensions_bag_key(dimensions: Mapping[str, str] | None = None) -> str:
  """Stable serialization of a bag for grouping keys (account + bag = the aggregation identity of a generated line).
  Keys sorted as Array.prototype.sort sorts strings (by UTF-16 code units, so '10' before '6'); '' means "no
  dimensions" (an empty bag keys as '[]'). Callers must pass a NORMALIZED bag."""
  if dimensions is None:
    return ""
  ordered = js_key_order(dict(dimensions))
  return js_stringify([[key, dimensions[key]] for key in sorted(ordered, key=_utf16_key)])


def _union(lines: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, None]]:
  """dim_no -> the codes tagged under it, both in first-seen order (the TS's Map of Sets)."""
  union: dict[str, dict[str, None]] = {}
  for line in lines:
    for dim_no, code in normalize_line_dimensions(line).items():
      union.setdefault(dim_no, {})[code] = None
  return union


_INT4_MAX = 2147483647


async def _rows(session: AsyncSession, statement: Any, params: Mapping[str, Any]) -> list[dict[str, Any]] | None:
  """One read in a savepoint; None when the database refused it (the caller fails open)."""
  try:
    async with session.begin_nested():
      return [dict(row) for row in (await session.execute(statement, dict(params))).mappings()]
  except SQLAlchemyError:
    return None


async def validate_entry_dimensions(session: AsyncSession, company_id: UUID, lines: Iterable[Mapping[str, Any]]) -> None:
  """Soft registry validation of the dimensions a set of entry lines references. Called from the draft writers after
  balance validation and before any insert, so a rejection leaves no orphan rows.

  1. Untagged entries are free: no line carries a dimension, no query.
  2. Companies without company_settings.dimensions_enabled keep the historic free-text passthrough.
  3. Enabled companies get referential validation: a dimension number with no `dimensions` row, any code of an
     archived dimension, a code with no `dimension_values` row, or an archived value rejects the whole entry with a
     DimensionValidationError naming every offending code and its dimension.

  At most three queries per entry, never per line. Query errors fail OPEN (validation is skipped): a transient DB
  error must not block bookkeeping. Reversal/storno/correction paths bypass this function (BFL 5 kap 5 §: the storno
  mirrors the original even if a value has since been archived), as do accrual dissolutions.
  """
  # 1. Union of normalized dimension maps across all lines.
  union = _union(lines)
  if not union:
    return

  # 2. Toggle gate. A missing row or a query error means passthrough (fail-open).
  settings = await _rows(session, text("SELECT dimensions_enabled FROM company_settings WHERE company_id = :c"), {"c": company_id})
  if settings is None or len(settings) > 1:
    # maybeSingle() errors on more than one row; the error fails open.
    return
  if not (settings and settings[0].get("dimensions_enabled")):
    return

  # 3a. Registry rows for every referenced dimension number: one query. The name rides along so every message names
  #     the actual dimension. A number the integer column cannot hold is refused by the database: fail open.
  numbers = [js_to_number(dim_no) for dim_no in union]
  if any(not n.is_integer() or n > _INT4_MAX for n in numbers):
    return
  dim_rows = await _rows(
    session,
    text("SELECT id, sie_dim_no, name, is_active FROM dimensions WHERE company_id = :c AND sie_dim_no IN :nos").bindparams(bindparam("nos", expanding=True)),
    {"c": company_id, "nos": [int(n) for n in numbers]},
  )
  if dim_rows is None:
    return

  dim_id_by_no: dict[str, str] = {}
  name_by_no: dict[str, str] = {}
  archived_dim_nos: set[str] = set()
  for row in dim_rows:
    dim_no = str(row["sie_dim_no"])
    dim_id_by_no[dim_no] = str(row["id"])
    if row.get("name"):
      name_by_no[dim_no] = row["name"]
    if row.get("is_active") is False:
      archived_dim_nos.add(dim_no)

  def named(dim_no: str) -> dict[str, str]:
    name = name_by_no.get(dim_no)
    return {"dimension_name": name} if name else {}

  issues: list[DimensionValidationIssue] = []
  known_dim_ids: list[str] = []
  for dim_no, codes in union.items():
    dim_id = dim_id_by_no.get(dim_no)
    if not dim_id:
      issues.append({"sie_dim_no": dim_no, "code": None, "reason": "unknown_dimension"})
    elif dim_no in archived_dim_nos:
      # Every code under an archived dimension is refused, whether or not the value itself is active.
      issues.extend({"sie_dim_no": dim_no, "code": code, "reason": "archived_dimension", **named(dim_no)} for code in codes)  # type: ignore[misc]
    else:
      known_dim_ids.append(dim_id)

  # 3b. Value rows for every referenced (dimension, code) pair: one query. Lookups key on (dimension_id, code), so a
  #     same-named code under another referenced dimension cannot cause a false pass.
  if known_dim_ids:
    all_codes = list(dict.fromkeys(code for codes in union.values() for code in codes))
    value_rows = await _rows(
      session,
      text("SELECT dimension_id, code, is_active FROM dimension_values WHERE company_id = :c AND dimension_id IN :ids AND code IN :codes").bindparams(
        bindparam("ids", expanding=True), bindparam("codes", expanding=True)
      ),
      {"c": company_id, "ids": [UUID(i) for i in known_dim_ids], "codes": all_codes},
    )
    if value_rows is None:
      return

    active_by_key = {(str(row["dimension_id"]), row["code"]): row["is_active"] for row in value_rows}
    for dim_no, codes in union.items():
      dim_id = dim_id_by_no.get(dim_no)
      if not dim_id or dim_no in archived_dim_nos:
        continue
      for code in codes:
        is_active = active_by_key.get((dim_id, code))
        if is_active is None:
          issues.append({"sie_dim_no": dim_no, "code": code, "reason": "unknown_value", **named(dim_no)})  # type: ignore[typeddict-item]
        elif not is_active:
          issues.append({"sie_dim_no": dim_no, "code": code, "reason": "archived_value", **named(dim_no)})  # type: ignore[typeddict-item]

  if issues:
    raise DimensionValidationError(issues)
