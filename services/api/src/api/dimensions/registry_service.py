"""The dimension registry (SIE #DIM: kostnadsställe, projekt and custom dimensions): list, create,
rename/archive/reorder, delete, and creating a value (#OBJEKT) under a dimension (port of
src/lib/dimensions/registry-service.ts, ported early by ledger.api.01). One implementation behind the dashboard routes
(/dimensions), the v1 routes and operations and the MCP tools, so every door applies the same rules:

- numbers 1-19 carry SIE's standardized meanings (1 kostnadsställe, 6 projekt, 7 anställd, ...) and 20+ are free; an
  omitted number takes the next free one from 20, an explicit one anywhere in 1-9999 must be unused;
- a parent (#UNDERDIM) must be an existing dimension, never itself;
- a system dimension (1, 6) is never renamed or deleted; archiving and reordering it is allowed;
- a dimension tagged on any posted or reversed line cannot be deleted: the DB guard
  (enforce_dimension_registry_guards) is the single source of truth and its message, which names the dimension, is
  passed on;
- a value is created under a dimension of the same company, may be created archived (is_active=false), carries
  start/end dates only on an accumulating dimension (resets_annually=false, e.g. projekt), and its code is unique
  within the dimension (the DB UNIQUE is the arbiter);
- a value is renamed, archived or dated, never recoded (the code is on posted lines);
- every value write emits its events (api.dimensions.value_events, accounted#193).
"""

from collections.abc import Mapping, Set
from datetime import date
from typing import Any

from api.accounts.ops import LedgerOperationContext, OperationOutcome, attempt, db_message, failure, sqlstate
from api.common.error_messages import get_error_message
from api.dimensions.ensure import ensure_company_dimensions
from api.dimensions.value_events import dimension_value_snapshot, emit_dimension_value_events

DIMENSION_COLUMNS = "id, sie_dim_no, name, parent_sie_dim_no, resets_annually, is_system, is_active, sort_order"

# The system dimensions ensure_company_dimensions seeds: Kostnadsställe, Projekt.
SYSTEM_DIMENSION_NUMBERS = (1, 6)


def next_free_dimension_number(taken: Set[int], start: int = 20) -> int:
  """First free custom number: SIE leaves 20 and up unreserved."""
  n = start
  while n in taken:
    n += 1
  return n


async def _ensure_system_dimensions(ctx: LedgerOperationContext) -> OperationOutcome | None:
  try:
    async with ctx.session.begin_nested():
      await ensure_company_dimensions(ctx.session, ctx.company_id)
  except Exception as error:
    ctx.log.error("ensure_company_dimensions failed", error=str(error))  # noqa: TRY400 (the TS's log.error)
    return failure("UNKNOWN_ERROR", error=error)
  return None


async def list_dimensions(ctx: LedgerOperationContext) -> OperationOutcome:
  """The registry with every value nested, dimensions by sort_order then number, values by code. Seeds the system
  dims first, so the list is never empty. The MCP tools read the registry through this function too, so no door can
  see a shorter registry than another."""
  ensured = await _ensure_system_dimensions(ctx)
  if ensured:
    return ensured

  dims = await attempt(
    ctx.session,
    f"SELECT {DIMENSION_COLUMNS} FROM dimensions WHERE company_id = :c ORDER BY sort_order ASC, sie_dim_no ASC",
    {"c": ctx.company_id},
  )
  if dims.error is not None:
    ctx.log.error("dimension list failed", error=str(dims.error))
    return failure("UNKNOWN_ERROR", error=dims.error)

  values = await attempt(
    ctx.session,
    # Postgres' default collation orders code as PostgREST's .order('code') did.
    "SELECT id, dimension_id, code, name, is_active, start_date, end_date FROM dimension_values WHERE company_id = :c ORDER BY code ASC, id ASC",
    {"c": ctx.company_id},
  )
  if values.error is not None:
    ctx.log.error("dimension value list failed", error=str(values.error))
    return failure("UNKNOWN_ERROR", error=values.error)

  by_dimension: dict[Any, list[dict[str, Any]]] = {}
  for v in values.rows:
    by_dimension.setdefault(v["dimension_id"], []).append(
      {"id": v["id"], "code": v["code"], "name": v["name"], "is_active": v["is_active"], "start_date": v["start_date"], "end_date": v["end_date"]}
    )

  dimensions = [{**d, "values": by_dimension.get(d["id"], [])} for d in dims.rows]
  return OperationOutcome(ok=True, data={"dimensions": dimensions})


def _as_date(value: str | None) -> date | None:
  """An ISO date the schema validated, as the date column takes it."""
  return date.fromisoformat(value) if value is not None else None


def _number_taken(sie_dim_no: int) -> OperationOutcome:
  return failure("DIMENSION_NUMBER_TAKEN", details={"sie_dim_no": sie_dim_no}, message_sv=f"Dimension {sie_dim_no} finns redan i registret.")


async def create_dimension(ctx: LedgerOperationContext, body: Mapping[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """Create a custom dimension (`body`: name, and optionally sie_dim_no, resets_annually, parent_sie_dim_no)."""
  session, company_id, log = ctx.session, ctx.company_id, ctx.log
  # The system dims 1 and 6 are seeded lazily, and they are what make a parent of 1 or 6 valid. A dry run writes
  # nothing (it is also the MCP staging preview), so it counts them as present instead of seeding them.
  if not dry_run:
    ensured = await _ensure_system_dimensions(ctx)
    if ensured:
      return ensured

  existing = await attempt(session, "SELECT sie_dim_no FROM dimensions WHERE company_id = :c", {"c": company_id})
  if existing.error is not None:
    log.error("dimension number lookup failed", error=str(existing.error))
    return failure("UNKNOWN_ERROR", error=existing.error)
  taken = {row["sie_dim_no"] for row in existing.rows}
  taken.update(SYSTEM_DIMENSION_NUMBERS)

  auto_picked = body.get("sie_dim_no") is None
  sie_dim_no = next_free_dimension_number(taken) if auto_picked else int(body["sie_dim_no"])
  if not auto_picked and sie_dim_no in taken:
    return _number_taken(sie_dim_no)

  parent = body.get("parent_sie_dim_no")
  if parent is not None:
    parent = int(parent)
    if parent == sie_dim_no:
      return failure(
        "DIMENSION_PARENT_INVALID",
        details={"parent_sie_dim_no": parent},
        message_sv="En dimension kan inte vara sin egen överordnade dimension.",
      )
    if parent not in taken:
      return failure(
        "DIMENSION_PARENT_INVALID",
        details={"parent_sie_dim_no": parent},
        message_sv=f"Överordnad dimension {parent} finns inte i registret.",
      )

  row = {
    "company_id": company_id,
    "name": body["name"],
    "parent_sie_dim_no": parent,
    "resets_annually": body["resets_annually"] if body.get("resets_annually") is not None else True,
    "is_system": False,
    "is_active": True,
    # System dims 1/6 sit at sort_order 10/20; custom dims trail them.
    "sort_order": 100,
  }

  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview={**row, "sie_dim_no": sie_dim_no, "number_auto_picked": auto_picked})

  async def insert(dim_no: int) -> Any:
    return await attempt(
      session,
      f"""
        INSERT INTO dimensions (company_id, sie_dim_no, name, parent_sie_dim_no, resets_annually, is_system, is_active, sort_order)
        VALUES (:company_id, :sie_dim_no, :name, :parent_sie_dim_no, :resets_annually, false, true, :sort_order)
        RETURNING {DIMENSION_COLUMNS}
      """,
      {
        "company_id": company_id,
        "sie_dim_no": dim_no,
        "name": row["name"],
        "parent_sie_dim_no": row["parent_sie_dim_no"],
        "resets_annually": row["resets_annually"],
        "sort_order": row["sort_order"],
      },
    )

  result = await insert(sie_dim_no)
  # An auto-picked number can race a concurrent create or SIE import between the read and the insert. The UNIQUE is
  # the arbiter: retry once past the loser instead of refusing a number the caller never chose.
  if sqlstate(result.error) == "23505" and auto_picked:
    sie_dim_no = next_free_dimension_number(taken, sie_dim_no + 1)
    result = await insert(sie_dim_no)
  if result.error is not None:
    if sqlstate(result.error) == "23505":
      return _number_taken(sie_dim_no)
    log.error("dimension create failed", error=str(result.error))
    return failure("UNKNOWN_ERROR", error=result.error)

  return OperationOutcome(ok=True, data={"dimension": result.first}, created=True)


async def create_dimension_value(ctx: LedgerOperationContext, dimension_id: str, body: Mapping[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """Create a value (SIE #OBJEKT) under a dimension. `body` is already shaped by the door's schema (strict Fortnox
  code, end_date not before start_date); this holds the rules that need the database: the dimension must belong to
  the company, dates only on an accumulating dimension, and the code must be free in the dimension. A dry run checks
  the dimension and the date rule and writes nothing."""
  session, company_id, log = ctx.session, ctx.company_id, ctx.log
  dim = await attempt(
    session, "SELECT id, sie_dim_no, name, resets_annually FROM dimensions WHERE id = :id AND company_id = :c", {"id": dimension_id, "c": company_id}
  )
  if dim.error is not None:
    log.error("dimension fetch failed", error=str(dim.error))
    return failure("UNKNOWN_ERROR", error=dim.error)
  dimension = dim.first
  if not dimension:
    return failure("DIMENSION_NOT_FOUND", details={"dimension_id": dimension_id})

  # Value dates only make sense on accumulating dimensions (projekt-style ranges). An explicit null is a harmless
  # no-op; an actual date is refused.
  if dimension["resets_annually"] and (body.get("start_date") is not None or body.get("end_date") is not None):
    return failure("DIMENSION_VALUE_DATES_NOT_ALLOWED", details={"dimension_id": dimension_id})

  value = {
    "dimension_id": dimension_id,
    "code": body["code"],
    "name": body["name"],
    "is_active": body["is_active"] if body.get("is_active") is not None else True,
    "start_date": body.get("start_date"),
    "end_date": body.get("end_date"),
  }

  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview={"id": None, **value, "created_at": None})

  inserted = await attempt(
    session,
    """
      INSERT INTO dimension_values (company_id, dimension_id, code, name, is_active, start_date, end_date)
      VALUES (:company_id, :dimension_id, :code, :name, :is_active, :start_date, :end_date)
      RETURNING id, dimension_id, code, name, is_active, start_date, end_date, created_at
    """,
    {
      "company_id": company_id,
      **value,
      "dimension_id": dimension["id"],
      "start_date": _as_date(value["start_date"]),
      "end_date": _as_date(value["end_date"]),
    },
  )
  if inserted.error is not None:
    if sqlstate(inserted.error) == "23505":
      return failure("DIMENSION_VALUE_DUPLICATE_CODE", details={"code": body["code"]})
    log.error("dimension value insert failed", error=str(inserted.error))
    return failure("DIMENSION_VALUE_CREATE_FAILED", details={"reason": get_error_message(inserted.error)})
  created = inserted.first
  await emit_dimension_value_events(session, company_id=company_id, user_id=str(ctx.user_id), before=None, after=dimension_value_snapshot(created, dimension))
  return OperationOutcome(ok=True, data=created, created=True)


VALUE_COLUMNS = "id, dimension_id, code, name, is_active, start_date, end_date"


async def update_dimension_value(
  ctx: LedgerOperationContext, dimension_id: str, value_id: str, body: Mapping[str, Any], *, dry_run: bool = False
) -> OperationOutcome:
  """Rename, archive or unarchive a value, or set its dates (registry-service.ts updateDimensionValue, ledger.delta.02,
  ported early by ledger.delta.01): a sparse update of what the caller sent (the code is immutable: it is on posted
  lines). The value must be the company's and the dimension's; dates only on an accumulating dimension. A dry run
  answers the value as it would be and writes nothing. The write emits its events (renamed, archived, unarchived), so
  the dashboard and v1 cannot differ in what they announce."""
  session, company_id, log = ctx.session, ctx.company_id, ctx.log
  current = await attempt(
    session,
    """
      SELECT v.id, v.dimension_id, v.code, v.name, v.is_active, v.start_date, v.end_date,
             d.sie_dim_no, d.name AS dimension_name, d.resets_annually
      FROM dimension_values v JOIN dimensions d ON d.id = v.dimension_id
      WHERE v.id = :value_id AND v.dimension_id = :id AND v.company_id = :c
    """,
    {"value_id": value_id, "id": dimension_id, "c": company_id},
  )
  if current.error is not None:
    log.error("dimension value fetch failed", error=str(current.error))
    return failure("UNKNOWN_ERROR", error=current.error)
  row = current.first
  if not row:
    return failure("DIMENSION_VALUE_NOT_FOUND")
  dimension = {"sie_dim_no": row["sie_dim_no"], "name": row["dimension_name"]}
  before = {key: row[key] for key in ("id", "dimension_id", "code", "name", "is_active", "start_date", "end_date")}

  # Value dates only make sense on accumulating dimensions (projekt-style ranges). An explicit null (clear) is always
  # allowed.
  if row["resets_annually"] and (body.get("start_date") is not None or body.get("end_date") is not None):
    return failure("DIMENSION_VALUE_DATES_NOT_ALLOWED")

  # Sparse update: only the fields the caller actually sent.
  changes = {key: body[key] for key in ("name", "is_active", "start_date", "end_date") if key in body}

  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview={**before, **changes})

  params = {key: _as_date(value) if key in ("start_date", "end_date") else value for key, value in changes.items()}
  assignments = ", ".join(f"{key} = :{key}" for key in changes) or "id = id"
  updated = await attempt(
    session,
    f"""
      UPDATE dimension_values SET {assignments}
      WHERE id = :value_id AND dimension_id = :id AND company_id = :c
      RETURNING {VALUE_COLUMNS}
    """,
    {**params, "value_id": value_id, "id": dimension_id, "c": company_id},
  )
  if updated.error is not None:
    log.error("dimension value update failed", error=str(updated.error))
    return failure("DIMENSION_VALUE_UPDATE_FAILED", details={"reason": get_error_message(updated.error)})
  # Gone between the read and the write.
  if not updated.first:
    return failure("DIMENSION_VALUE_NOT_FOUND")
  await emit_dimension_value_events(
    session, company_id=company_id, user_id=str(ctx.user_id), before=before, after=dimension_value_snapshot(updated.first, dimension)
  )
  return OperationOutcome(ok=True, data=updated.first)


async def update_dimension(ctx: LedgerOperationContext, dimension_id: str, body: Mapping[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """Rename, archive or reorder a dimension (`body`: the keys the caller sent of name, is_active, sort_order)."""
  session, company_id, log = ctx.session, ctx.company_id, ctx.log
  read = await attempt(session, "SELECT id, name, is_system FROM dimensions WHERE id = :id AND company_id = :c", {"id": dimension_id, "c": company_id})
  if read.error is not None:
    log.error("dimension fetch failed", error=str(read.error))
    return failure("UNKNOWN_ERROR", error=read.error)
  existing = read.first
  if not existing:
    return failure("DIMENSION_NOT_FOUND")
  if existing["is_system"] and "name" in body and body["name"] != existing["name"]:
    return failure("DIMENSION_SYSTEM_RENAME")

  # Sparse update: only the fields the caller sent. sie_dim_no and is_system are immutable at the DB level and never
  # accepted here.
  changes = {key: body[key] for key in ("name", "is_active", "sort_order") if key in body and body[key] is not None}
  if "sort_order" in changes:
    changes["sort_order"] = int(changes["sort_order"])

  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview={"dimension_id": dimension_id, "changes": changes})

  # PostgREST's update with an empty body changed nothing and answered the row; so does `SET id = id`.
  assignments = ", ".join(f"{key} = :{key}" for key in changes) or "id = id"
  updated = await attempt(
    session,
    f"UPDATE dimensions SET {assignments} WHERE id = :id AND company_id = :c RETURNING {DIMENSION_COLUMNS}",
    {**changes, "id": dimension_id, "c": company_id},
  )
  if updated.error is not None or not updated.first:
    error = updated.error if updated.error is not None else Exception("Cannot coerce the result to a single JSON object")
    log.error("dimension update failed", error=str(error))
    return failure("DIMENSION_UPDATE_FAILED", details={"reason": get_error_message(error)})
  return OperationOutcome(ok=True, data=updated.first)


async def delete_dimension(ctx: LedgerOperationContext, dimension_id: str, *, dry_run: bool = False) -> OperationOutcome:
  """Delete a custom dimension nobody has booked on. Values cascade, and the value retention trigger fires on the
  cascade too, so nothing booked can be pulled out from under a verifikat."""
  session, company_id, log = ctx.session, ctx.company_id, ctx.log
  read = await attempt(
    session, "SELECT id, name, sie_dim_no, is_system FROM dimensions WHERE id = :id AND company_id = :c", {"id": dimension_id, "c": company_id}
  )
  if read.error is not None:
    log.error("dimension fetch failed", error=str(read.error))
    return failure("UNKNOWN_ERROR", error=read.error)
  existing = read.first
  if not existing:
    return failure("DIMENSION_NOT_FOUND")
  if existing["is_system"]:
    return failure("DIMENSION_SYSTEM_DELETE")

  if dry_run:
    # Whether a posted line references the number is the DB guard's call at delete time; the preview says what
    # would be removed.
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={"dimension_id": dimension_id, "sie_dim_no": existing["sie_dim_no"], "name": existing["name"], "values_cascade": True},
    )

  deleted = await attempt(session, "DELETE FROM dimensions WHERE id = :id AND company_id = :c RETURNING id", {"id": dimension_id, "c": company_id})
  if deleted.error is not None:
    # P0001 = plpgsql RAISE EXCEPTION: the registry guard (or the value retention trigger on the cascade) refusing
    # the delete. Its Swedish message names the dimension or code, so it is passed on verbatim.
    if sqlstate(deleted.error) == "P0001":
      return failure("DIMENSION_REFERENCED", message_sv=db_message(deleted.error))
    log.error("dimension delete failed", error=str(deleted.error))
    return failure("DIMENSION_DELETE_FAILED", details={"reason": get_error_message(deleted.error)})
  if not deleted.rows:
    return failure("DIMENSION_NOT_FOUND")
  return OperationOutcome(ok=True, data={"deleted": True, "dimension_id": dimension_id})
