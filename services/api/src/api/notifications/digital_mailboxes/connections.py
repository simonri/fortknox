"""digital_mailbox_connections: one row per company and provider, holding both directions (port of
src/lib/digital-mailboxes/connections.ts).

A row is a dict with the table's columns, its values as PostgREST's JSON carried them (`pg_row`). A patch takes such values, or
datetimes and UUIDs. The routes that write gate on the company admin first; the crons and the webhooks read across companies."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import DateTime, RowMapping, Table, Uuid, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.dates import js_date_parse
from api.bookkeeping.rows import pg_row
from api.common.js_error import js_slice
from api.common.observability.redact import iso_string
from api.models.channels import DigitalMailboxConnection
from api.notifications.digital_mailboxes.types import DigitalMailboxProviderId

_TABLE: Table = DigitalMailboxConnection.__table__  # type: ignore[assignment]

type Connection = dict[str, Any]

# How far back a newly connected mailbox is read: invoices that came in just before the connection still need booking.
RECEIVE_LOOKBACK_DAYS = 30

# provider_meta key for an access request to a sender the company already has at the provider through another service (Kivra's
# request_access): {ref, status: 'pending' | 'rejected', requested_at, requested_by}. Kept beside send_state, which stays off until the
# provider accepts: everything that sends reads send_state 'active' and nothing else.
SENDER_REQUEST_KEY = "sender_request"

# A connection failing for this long is not healing by being retried: the team is told, once per failure.
CONNECTION_STUCK_AFTER_MS = 24 * 60 * 60 * 1000

# provider_meta keys for a failing connection. last_error_at is the time of the latest failed contact (what the Inkorg shows) and moves
# on every retry, so the start of a failure is kept beside it: `failing_since`, when a sweep first saw the connection failing, and
# `failure_reported`, the failing_since of the failure the team was told about.
_FAILING_SINCE_KEY = "failing_since"
_FAILURE_REPORTED_KEY = "failure_reported"


def receive_since_from(now: datetime | None = None) -> str:
  return iso_string((now or datetime.now(UTC)) - timedelta(days=RECEIVE_LOOKBACK_DAYS))


def _row(mapping: RowMapping | None) -> Connection | None:
  return None if mapping is None else pg_row({key: str(value) if isinstance(value, str) else value for key, value in mapping.items()})


def _values(patch: dict[str, Any]) -> dict[str, Any]:
  def value(column: str, given: Any) -> Any:
    column_type = _TABLE.c[column].type
    if isinstance(given, str) and isinstance(column_type, DateTime):
      return datetime.fromisoformat(given)
    if isinstance(given, str) and isinstance(column_type, Uuid):
      return UUID(given)
    return given

  return {column: value(column, given) for column, given in patch.items()}


async def _read(session: AsyncSession, where: str, params: dict[str, Any]) -> list[Connection]:
  rows = (await session.execute(text(f"SELECT * FROM digital_mailbox_connections WHERE {where}"), params)).mappings()
  return [connection for row in rows if (connection := _row(row)) is not None]


async def get_connection(session: AsyncSession, company_id: UUID | str, provider: str) -> Connection | None:
  rows = await _read(session, "company_id = :c AND provider = :p", {"c": UUID(str(company_id)), "p": provider})
  return rows[0] if rows else None


async def list_connections(session: AsyncSession, company_id: UUID | str) -> list[Connection]:
  return await _read(session, "company_id = :c", {"c": UUID(str(company_id))})


async def upsert_connection(session: AsyncSession, company_id: UUID | str, provider: DigitalMailboxProviderId, patch: dict[str, Any]) -> Connection:
  """Create the company's row for the provider, or change it: one row per (company, provider)."""
  values = {"company_id": UUID(str(company_id)), "provider": provider, **_values(patch)}
  statement = insert(_TABLE).values(values).on_conflict_do_update(index_elements=["company_id", "provider"], set_=values).returning(_TABLE)
  row = _row((await session.execute(statement)).mappings().one())
  assert row is not None
  return row


async def update_connection(session: AsyncSession, connection: Connection, patch: dict[str, Any]) -> None:
  await session.execute(
    update(_TABLE)
    .where(_TABLE.c.id == UUID(str(connection["id"])), _TABLE.c.company_id == UUID(str(connection["company_id"])))
    .values(_values(patch))
    .execution_options(synchronize_session=False)
  )


async def list_receiving_connections(session: AsyncSession, provider: DigitalMailboxProviderId | None = None) -> list[Connection]:
  """The rows the sync reads: receiving switched on or waiting for the provider's confirmation."""
  only = " AND provider = :p" if provider else ""
  return await _read(session, f"receive_state IN ('pending', 'active'){only} ORDER BY last_synced_at ASC NULLS FIRST", {"p": provider} if provider else {})


async def find_receiving_connection(session: AsyncSession, provider: str, ref: dict[str, str | None]) -> Connection | None:
  """The live receiving row for a provider account: `accountRef` (Kivra company_key), `mailboxRef` (Billo enrolment), or both."""
  given = {column: value for column, value in (("account_ref", ref.get("accountRef")), ("mailbox_ref", ref.get("mailboxRef"))) if value}
  if not given:
    return None
  matches = "".join(f" AND {column} = :{column}" for column in given)
  rows = await _read(session, f"provider = :p AND receive_state IN ('pending', 'active'){matches} LIMIT 1", {"p": provider, **given})
  return rows[0] if rows else None


def sender_request_of(connection: Connection | None) -> dict[str, Any] | None:
  """The connection's sender access request (`{ref, status, requested_at, requested_by}`), when one was made and the sender is not
  active."""
  if not connection or connection["send_state"] == "active":
    return None
  request = (connection.get("provider_meta") or {}).get(SENDER_REQUEST_KEY)
  if not isinstance(request, dict):
    return None
  ref, status, requested_at, requested_by = (request.get(key) for key in ("ref", "status", "requested_at", "requested_by"))
  if not isinstance(ref, str) or not ref or status not in ("pending", "rejected"):
    return None
  return {
    "ref": ref,
    "status": status,
    "requested_at": requested_at if isinstance(requested_at, str) else "",
    "requested_by": requested_by if isinstance(requested_by, str) else None,
  }


def without_sender_request(meta: dict[str, Any] | None) -> dict[str, Any]:
  """provider_meta without the sender access request."""
  return {key: value for key, value in (meta or {}).items() if key != SENDER_REQUEST_KEY}


async def update_connection_if_unchanged(session: AsyncSession, connection: Connection, patch: dict[str, Any]) -> Connection | None:
  """Patch the row only if it is still as it was read (updated_at moves on every write): the changed row, or None when something wrote
  it meanwhile."""
  statement = (
    update(_TABLE)
    .where(
      _TABLE.c.id == UUID(str(connection["id"])),
      _TABLE.c.company_id == UUID(str(connection["company_id"])),
      _TABLE.c.updated_at == _values({"updated_at": connection["updated_at"]})["updated_at"],
    )
    .values(_values(patch))
    .returning(_TABLE)
    .execution_options(synchronize_session=False)
  )
  return _row((await session.execute(statement)).mappings().one_or_none())


async def list_pending_sender_connections(session: AsyncSession) -> list[Connection]:
  """The rows whose sender access request waits for the provider: the cron follows them up."""
  return await _read(session, f"provider_meta -> '{SENDER_REQUEST_KEY}' ->> 'status' = 'pending' AND send_state <> 'active'", {})


def connection_error(message: str) -> dict[str, Any]:
  """The error a person or operator reads on the connection, cut to the column's limit."""
  return {"last_error": js_slice(message, 500), "last_error_at": iso_string(datetime.now(UTC))}


def failure_bookkeeping(connection: Connection, now_ms: float) -> dict[str, Any] | None:
  """What a sweep records in provider_meta about the connection's failure, as the row was read: `{providerMeta, report}`, None when
  nothing changes. A new failure starts the clock (at its last_error_at), a healed one clears both keys, and a failure past
  CONNECTION_STUCK_AFTER_MS that has not been reported is marked reported: `report` says the team is to be told."""
  meta: dict[str, Any] = connection.get("provider_meta") or {}
  recorded = meta.get(_FAILING_SINCE_KEY)
  since = recorded if isinstance(recorded, str) else None
  if not connection["last_error"]:
    if since is None and _FAILURE_REPORTED_KEY not in meta:
      return None
    return {"providerMeta": {k: v for k, v in meta.items() if k not in (_FAILING_SINCE_KEY, _FAILURE_REPORTED_KEY)}, "report": False}
  if since is None:
    started = connection["last_error_at"]
    if started is None:
      started = iso_string(datetime.fromtimestamp(now_ms / 1000, UTC))
    return {"providerMeta": {**meta, _FAILING_SINCE_KEY: started}, "report": False}
  since_ms = js_date_parse(since)
  if since_ms is None or now_ms - since_ms < CONNECTION_STUCK_AFTER_MS or meta.get(_FAILURE_REPORTED_KEY) == since:
    return None
  return {"providerMeta": {**meta, _FAILURE_REPORTED_KEY: since}, "report": True}


async def write_provider_meta_if_unchanged(session: AsyncSession, connection: Connection, provider_meta: dict[str, Any]) -> bool:
  """Write provider_meta onto the row as it was read: it never puts an older provider_meta back over one changed meanwhile (the Billo
  connect flow keeps the postal address there), and of two sweeps that see the same failure only one reports it. True when this call
  wrote it."""
  return await update_connection_if_unchanged(session, connection, {"provider_meta": provider_meta}) is not None


def summarise_connection(row: Connection) -> dict[str, Any]:
  """What the dashboard shows: never the provider's keys. `send_request` says the company is a sender through another service and
  Fortknox's access request waits for the provider, or was rejected; `postal_address` is Billo's, the one that scans to the mailbox."""
  request = sender_request_of(row)
  return {
    "provider": row["provider"],
    "receive_state": row["receive_state"],
    "receive_connected_at": row["receive_connected_at"],
    "last_synced_at": row["last_synced_at"],
    "send_state": row["send_state"],
    "send_activated_at": row["send_activated_at"],
    "send_request": request["status"] if request else None,
    "last_error": row["last_error"],
    "last_error_at": row["last_error_at"],
    "postal_address": (row.get("provider_meta") or {}).get("billo_address"),
  }


async def list_started_receiving(session: AsyncSession, provider: DigitalMailboxProviderId, company_ids: list[str]) -> list[Connection]:
  """Those of the companies whose receiving is active or waits for the provider."""
  return await _read(
    session,
    "provider = :p AND company_id = ANY(:ids) AND receive_state IN ('pending', 'active')",
    {"p": provider, "ids": [UUID(company_id) for company_id in company_ids]},
  )


async def end_receiving(session: AsyncSession, provider: DigitalMailboxProviderId, account_ref: str) -> int:
  """End the receiving connections of a provider account: how many there were."""
  ended = await session.scalars(
    update(_TABLE)
    .where(_TABLE.c.provider == provider, _TABLE.c.account_ref == account_ref, _TABLE.c.receive_state.in_(("pending", "active")))
    .values(receive_state="ended", receive_ended_at=datetime.now(UTC))
    .returning(_TABLE.c.id)
    .execution_options(synchronize_session=False)
  )
  return len(ended.all())
