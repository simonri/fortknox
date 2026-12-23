"""The posting port's write: the business_events row, before the engine drafts anything (port of
src/lib/posting/store.ts). The link to the draft is the engine's write (business_event_link.py), so the engine never
imports this module.

Written on the request's session inside a savepoint: a refused write leaves the caller's transaction usable, which is
what lets shadow mode post through it. Unlike Accounted's separate HTTP write, an event is rolled back with a posting
that fails after it.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, TypedDict

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.business_event_evidence import BusinessEventEvidence
from api.bookkeeping.business_event_link import is_missing_table_error
from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.common.js_json import js_stringify, to_js_value
from api.common.observability.trace_column import trace_id_column, write_with_trace_id
from api.money import Number

# The party types business_events_party_type_check accepts: a type and an id, never a name.
type BusinessEventPartyType = Literal["customer", "supplier", "employee", "party"]


class BusinessEventTaxAmount(TypedDict):
  """One tax amount of an event, in SEK: `treatment` the one the producer booked under (standard_25, reverse_charge),
  when it knows it, `amount_sek` the tax the business line does not carry, deductible or payable, never negative."""

  tax: Literal["vat"]
  treatment: str | None
  amount_sek: Number


class BusinessEventRow(TypedDict):
  """A business_events row as the port writes it."""

  id: str
  company_id: str
  kind: str
  category: str | None
  occurred_on: str
  subject_type: str | None
  subject_id: str | None
  party_type: BusinessEventPartyType | None
  party_id: str | None
  currency: str | None
  amount: int | float | Decimal | None
  amount_sek: int | float | Decimal | None
  tax_amounts: list[BusinessEventTaxAmount]
  evidence: BusinessEventEvidence
  receipt_id: str | None
  pending_operation_id: str | None
  actor_type: str | None
  actor_label: str | None
  mapping_version: str | None
  jurisdiction: str
  idempotency_key: str | None


@dataclass(frozen=True, slots=True)
class RecordBusinessEventResult:
  status: Literal["recorded", "missing_table"]
  id: str | None = None


class BusinessEventWriteError(Exception):
  """A business event write the database refused."""

  def __init__(self, message: str | None, pg_code: str | None = None) -> None:
    super().__init__(f"business event record failed: {message if message is not None else 'unknown error'}")
    self.pg_code = pg_code


async def record_business_event(session: AsyncSession, row: BusinessEventRow) -> RecordBusinessEventResult:
  """recordBusinessEvent. Idempotent: the id is made before the write, so a retried write of the same row answers the
  row already there (unique violation on the id), and an event with an idempotency key already recorded answers that
  event's id. Raises on any other failure: the port decides by mode whether that stops the posting."""

  async def insert(trace_id: str | None) -> dict[str, Any]:
    return {"error": await _insert(session, {**row, **trace_id_column(trace_id)})}

  error = (await write_with_trace_id(insert))["error"]
  if error is None:
    return RecordBusinessEventResult("recorded", row["id"])
  if is_missing_table_error(error["code"]):
    return RecordBusinessEventResult("missing_table")
  if error["code"] == "23505":
    if row["idempotency_key"]:
      existing = await _id_of_key(session, row["company_id"], row["idempotency_key"])
      if existing is not None:
        return RecordBusinessEventResult("recorded", existing)
    return RecordBusinessEventResult("recorded", row["id"])
  raise BusinessEventWriteError(error["message"], error["code"])


async def _insert(session: AsyncSession, columns: Mapping[str, Any]) -> dict[str, str | None] | None:
  """The row as PostgREST inserted it: jsonb_populate_record casts each value to its column, so a value the column
  refuses is a refused write and not a driver error."""
  names = ", ".join(columns)
  try:
    async with session.begin_nested():
      await session.execute(
        text(f"INSERT INTO business_events ({names}) SELECT {names} FROM jsonb_populate_record(NULL::business_events, CAST(:row AS jsonb))"),
        {"row": js_stringify(to_js_value(dict(columns)))},
      )
  except DBAPIError as e:
    return {"code": pg_error_code(e), "message": pg_error_message(e)}
  return None


async def _id_of_key(session: AsyncSession, company_id: str, idempotency_key: str) -> str | None:
  try:
    async with session.begin_nested():
      found = await session.scalar(
        text("SELECT id FROM business_events WHERE company_id = CAST(:c AS uuid) AND idempotency_key = :k"), {"c": company_id, "k": idempotency_key}
      )
  except DBAPIError as e:
    raise BusinessEventWriteError(pg_error_message(e), pg_error_code(e)) from e
  return None if found is None else str(found)
