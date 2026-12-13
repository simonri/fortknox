"""The events a dimension value change emits (accounted#193; port of src/lib/dimensions/value-events.ts, ledger.api.09,
ported early by ledger.delta.01): created, renamed, archived and unarchived, each a public webhook event and a row in
the GET /events feed. An integration that keeps its own project list learns of a change without polling the register.

One definition of which change is which event, for every door that writes a value: the register service (dashboard,
v1, MCP and the approval of a staged create), "Importera befintliga koder" and the SIE import. A door that writes
dimension_values without going through here would leave the receivers silently out of date.

  - no value before:          created (a value created archived is only created)
  - name changed:             renamed, with previous_name
  - is_active true to false:  archived
  - is_active false to true:  unarchived

A change of dates alone emits nothing: the receivers track identity and status, and start/end dates ride along in
every payload.
"""

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.events.bus import event_bus
from api.events.types import (
  DimensionValueArchived,
  DimensionValueCreated,
  DimensionValueEventPayload,
  DimensionValueRenamed,
  DimensionValueSnapshot,
  DimensionValueUnarchived,
  event,
)

type DimensionValueEventType = Literal[
  "dimension_value.created",
  "dimension_value.renamed",
  "dimension_value.archived",
  "dimension_value.unarchived",
]

_PAYLOADS: dict[str, type[DimensionValueEventPayload]] = {
  "dimension_value.created": DimensionValueCreated,
  "dimension_value.renamed": DimensionValueRenamed,
  "dimension_value.archived": DimensionValueArchived,
  "dimension_value.unarchived": DimensionValueUnarchived,
}


def _state(value: Mapping[str, Any] | DimensionValueSnapshot) -> tuple[str, bool]:
  if isinstance(value, DimensionValueSnapshot):
    return value.name, value.is_active
  return value["name"], bool(value["is_active"])


type _ValueState = Mapping[str, Any] | DimensionValueSnapshot


def dimension_value_event_types(before: _ValueState | None, after: _ValueState) -> list[DimensionValueEventType]:
  """The events one write emits, in the order they are emitted. Pure."""
  if before is None:
    return ["dimension_value.created"]
  before_name, before_active = _state(before)
  after_name, after_active = _state(after)
  types: list[DimensionValueEventType] = []
  if before_name != after_name:
    types.append("dimension_value.renamed")
  if before_active and not after_active:
    types.append("dimension_value.archived")
  if not before_active and after_active:
    types.append("dimension_value.unarchived")
  return types


def _day(value: Any) -> str | None:
  if value is None:
    return None
  return value.isoformat() if isinstance(value, date) else str(value)


def dimension_value_snapshot(row: Mapping[str, Any], dimension: Mapping[str, Any]) -> DimensionValueSnapshot:
  """The value row as the doors read it, with the dimension it belongs to."""
  return DimensionValueSnapshot(
    id=str(row["id"]),
    dimension_id=str(row["dimension_id"]),
    sie_dim_no=int(dimension["sie_dim_no"]),
    dimension_name=dimension["name"],
    code=row["code"],
    name=row["name"],
    is_active=bool(row["is_active"]),
    start_date=_day(row.get("start_date")),
    end_date=_day(row.get("end_date")),
  )


async def emit_dimension_value_events(
  session: AsyncSession | None,
  *,
  company_id: UUID | str,
  user_id: UUID | str,
  before: Mapping[str, Any] | DimensionValueSnapshot | None,
  after: DimensionValueSnapshot,
) -> None:
  """Emit the events of one write, after it committed. Awaited, so the handlers (event_log, webhooks, extensions)
  finish inside the request; a handler failure never fails the write (the bus settles every handler)."""
  for event_type in dimension_value_event_types(before, after):
    previous_name = _state(before)[0] if event_type == "dimension_value.renamed" and before is not None else None
    payload = _PAYLOADS[event_type](dimension_value=after, previous_name=previous_name, user_id=str(user_id), company_id=str(company_id))
    await event_bus.emit(event(payload), session=session)


async def emit_dimension_values_created(
  session: AsyncSession | None,
  *,
  company_id: UUID | str,
  user_id: UUID | str,
  values: Sequence[DimensionValueSnapshot],
) -> None:
  """dimension_value.created for each value a bulk door inserted ("Importera befintliga koder", the SIE import).
  Accounted emitted eight at a time (BULK_EMIT_CONCURRENCY); here the handlers share the request's session, which takes
  one statement at a time, so they run one after another, in the values' order."""
  for after in values:
    await emit_dimension_value_events(session, company_id=company_id, user_id=user_id, before=None, after=after)
