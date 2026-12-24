"""src/lib/invoices/peppol-access.ts (ported early by invoicing.api.01): Peppol access per company.

Locked by default, requested by the company, switched on (with a monthly sending cap, and receiving when the company
chose it) by the plan rule (peppol-plan-rule.ts, invoicing.api.25) as soon as the company pays; operators can still
grant, adjust or disable a row by hand. Every transmission through the Access Point is billed per document and every receiving identifier takes
a contracted tenant slot, so the gate is a cost and contract control, and the product truth on the invoice page.

Accounted read through the user's client or the service role; both become the request session here, with the
company filter explicit.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import stockholm_wall_time_to_utc, today_iso_stockholm
from api.invoices.rows import select_one

type PeppolAccessStatus = Literal["requested", "enabled", "disabled"]

_ACCESS_COLUMNS = (
  "company_id, status, max_sends, receive_enabled, requested_at, requested_by, request_note, enabled_at, enabled_by, disabled_at, note, created_at, updated_at"
)


async def get_peppol_access(session: AsyncSession, company_id: UUID | str) -> dict[str, Any] | None:
  try:
    return await select_one(session, f"SELECT {_ACCESS_COLUMNS} FROM peppol_access WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)})
  except Exception as e:
    raise RuntimeError(f"Failed to read Peppol access: {e}") from e


def peppol_send_period_start(now: datetime | None = None) -> datetime:
  """The first instant of the current calendar month in Europe/Stockholm."""
  return stockholm_wall_time_to_utc(f"{today_iso_stockholm(now)[:8]}01", "00:00")


async def count_peppol_sends(session: AsyncSession, company_id: UUID | str, now: datetime | None = None) -> int:
  """Transmissions actually handed to the access point (a provider submission id exists) this calendar month.
  `submitted_at` is set when the access point accepts the document; a row without it falls back to when it was
  created."""
  try:
    row = await select_one(
      session,
      """
        SELECT count(*) AS n FROM peppol_deliveries
        WHERE company_id = CAST(:c AS uuid) AND provider_submission_id IS NOT NULL AND coalesce(submitted_at, created_at) >= :since
      """,
      {"c": str(company_id), "since": peppol_send_period_start(now)},
    )
  except Exception as e:
    raise RuntimeError(f"Failed to count Peppol sends: {e}") from e
  return int(row["n"]) if row else 0


def summarize_peppol_access(row: dict[str, Any] | None, sent_count: int) -> dict[str, Any]:
  """What the product shows and gates on. `max_sends` caps transmissions per calendar month in Europe/Stockholm;
  `sent_count` counts this month's real transmissions, so the cap resets on the 1st."""
  enabled = row is not None and row.get("status") == "enabled"
  max_sends = (row.get("max_sends") if row else None) if enabled else None
  return {
    "status": row["status"] if row and row.get("status") is not None else "none",
    "send_enabled": enabled,
    "receive_enabled": enabled and bool(row and row.get("receive_enabled")),
    "max_sends": max_sends,
    "sent_count": sent_count,
    "remaining_sends": None if max_sends is None else max(0, max_sends - sent_count),
    "requested_at": row.get("requested_at") if row else None,
    "enabled_at": row.get("enabled_at") if row else None,
  }


def peppol_receiving_on(registration_status: str | None) -> bool:
  """Receiving is on once the identifier is published at the access point, or while it is being published."""
  return registration_status in ("registered", "pending")


def peppol_connection_state(access: Mapping[str, Any] | None, registration_status: str | None) -> Literal["receiving", "sending", "off"]:
  """The company's Peppol connection in one word, read by the Peppol page and the Kopplingar row alike: receiving
  (identifier published), sending (access granted, nothing published) or off."""
  if peppol_receiving_on(registration_status):
    return "receiving"
  return "sending" if access is not None and access.get("send_enabled") else "off"


async def get_peppol_access_summary(session: AsyncSession, company_id: UUID | str) -> dict[str, Any]:
  row = await get_peppol_access(session, company_id)
  sent = await count_peppol_sends(session, company_id) if row is not None and row.get("status") == "enabled" else 0
  return summarize_peppol_access(row, sent)


async def check_peppol_send_permission(session: AsyncSession, company_id: UUID | str) -> dict[str, Any]:
  """The gate the send route asks before it touches the network: {ok: True, remaining} or {ok: False, code,
  summary} with code PEPPOL_ACCESS_REQUIRED | PEPPOL_SEND_LIMIT_REACHED."""
  row = await get_peppol_access(session, company_id)
  if row is None or row.get("status") != "enabled":
    return {"ok": False, "code": "PEPPOL_ACCESS_REQUIRED", "summary": summarize_peppol_access(row, 0)}
  sent = await count_peppol_sends(session, company_id)
  summary = summarize_peppol_access(row, sent)
  if summary["max_sends"] is not None and sent >= summary["max_sends"]:
    return {"ok": False, "code": "PEPPOL_SEND_LIMIT_REACHED", "summary": summary}
  return {"ok": True, "remaining": summary["remaining_sends"]}


async def _upsert_access(session: AsyncSession, company_id: UUID | str, values: dict[str, Any], failure: str) -> dict[str, Any]:
  """`.upsert(values, { onConflict: 'company_id' }).select('*').single()`: an omitted key leaves the stored column
  untouched (undefined values are dropped by JSON serialization in the TS)."""
  columns = ["company_id", *values]
  placeholders = ["CAST(:company_id AS uuid)", *(f":{k}" for k in values)]
  updates = ", ".join(f"{k} = EXCLUDED.{k}" for k in values)
  sql = f"""
    INSERT INTO peppol_access ({", ".join(columns)}) VALUES ({", ".join(placeholders)})
    ON CONFLICT (company_id) DO UPDATE SET {updates} RETURNING {_ACCESS_COLUMNS}
  """
  try:
    row = await select_one(session, sql, {"company_id": str(company_id), **values})
  except Exception as e:
    raise RuntimeError(f"Failed to {failure} Peppol access: {e}") from e
  if row is None:
    raise RuntimeError(f"Failed to {failure} Peppol access: no row")
  return row


async def request_peppol_access(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, note: str | None, *, wants_receiving: bool
) -> dict[str, Any]:
  """A company asks for access: {ok: True, row, created} or {ok: False, code} with code
  PEPPOL_ACCESS_ALREADY_ENABLED | PEPPOL_ACCESS_DISABLED. Idempotent: a second request keeps the first timestamp and
  choice (`created` False). `wants_receiving` is the company's own choice, kept on the row; it takes effect when access
  is switched on.

  A row the operators disabled stays disabled: a request would be switched on at once by the plan rule, so asking again
  goes through support. A plan that ended is not `disabled`; it leaves the row `requested`."""
  existing = await get_peppol_access(session, company_id)
  if existing is not None and existing.get("status") == "enabled":
    return {"ok": False, "code": "PEPPOL_ACCESS_ALREADY_ENABLED"}
  if existing is not None and existing.get("status") == "disabled":
    return {"ok": False, "code": "PEPPOL_ACCESS_DISABLED"}
  if existing is not None and existing.get("status") == "requested":
    return {"ok": True, "row": existing, "created": False}
  row = await _upsert_access(
    session,
    company_id,
    {"status": "requested", "requested_at": datetime.now(UTC), "requested_by": str(user_id), "request_note": note, "receive_enabled": wants_receiving},
    "request",
  )
  return {"ok": True, "row": row, "created": True}


_UNSET: Any = object()


async def set_peppol_access(
  session: AsyncSession,
  company_id: UUID | str,
  *,
  status: Literal["enabled", "disabled"],
  by: str,
  max_sends: int | None = _UNSET,
  receive_enabled: bool = _UNSET,
  note: str | None = _UNSET,
) -> dict[str, Any]:
  """Operator action: grant, adjust or withdraw access. An omitted option leaves the stored column untouched."""
  now = datetime.now(UTC)
  enabling = status == "enabled"
  values: dict[str, Any] = {"status": status}
  for key, value in (("max_sends", max_sends), ("receive_enabled", receive_enabled), ("note", note)):
    if value is not _UNSET:
      values[key] = value
  if enabling:
    values["enabled_at"] = now
    values["enabled_by"] = by
  values["disabled_at"] = None if enabling else now
  return await _upsert_access(session, company_id, values, "set")
