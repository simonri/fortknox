"""What the email provider reports about a sent invoice delivery or reminder, ported from the plpgsql bodies of
apply_invoice_delivery_provider_status, apply_invoice_delivery_provider_event, apply_invoice_reminder_provider_status and
invoice_delivery_provider_status_rank (db_objects: import_export, python_service). Called by the provider webhook only
(api.mailer.delivery_reports): a report names a message, not a company.

A late or repeated report never hides a worse outcome: the higher rank wins, and on the same rank the later report."""

from datetime import datetime
from typing import Any, Final, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.parties.rpc import RpcError

_RANKS: Final = {"delayed": 1, "delivered": 2, "complained": 3, "bounced": 4, "failed": 4, "suppressed": 4}
_RANK_SQL: Final = " ".join(["CASE current.status", *(f"WHEN '{status}' THEN {rank}" for status, rank in _RANKS.items()), "ELSE 0 END"])

type _Table = Literal["invoice_deliveries", "invoice_reminders"]


async def _apply(
  session: AsyncSession, table: _Table, provider: str | None, message_id: str | None, status: str, occurred_at: datetime | None, detail: str | None
) -> UUID | None:
  rank = _RANKS.get(status, 0)
  if rank == 0:
    kind = "delivery" if table == "invoice_deliveries" else "reminder"
    raise RpcError(f"unsupported invoice {kind} provider status: {status}", "22023")
  if provider is None or message_id is None:
    return None

  # A message that is no sent row here, or a delivery past its retention date, is acknowledged and dropped.
  kept = "AND pii_redacted_at IS NULL" if table == "invoice_deliveries" else ""
  target: Any = (
    await session.execute(
      text(f"""
        SELECT id, provider_status, provider_status_at, COALESCE(CAST(:at AS timestamptz), now()) AS observed_at FROM {table}
         WHERE provider = :provider AND provider_message_id = :message AND status = 'sent' {kept}
           FOR UPDATE
      """),
      {"at": occurred_at, "provider": provider, "message": message_id},
    )
  ).one_or_none()
  if target is None:
    return None

  current = _RANKS.get(target.provider_status or "", 0)
  repeated = rank == current and target.provider_status_at is not None and target.observed_at <= target.provider_status_at
  if rank < current or repeated:
    return target.id
  await session.execute(
    text(rf"""
      UPDATE {table}
         SET provider_status = :status, provider_status_at = :at,
             provider_status_detail = NULLIF(left(regexp_replace(COALESCE(:detail, ''), '\s+', ' ', 'g'), 500), '')
       WHERE id = :id
    """),
    {"status": status, "at": target.observed_at, "detail": detail, "id": target.id},
  )
  return target.id


async def apply_invoice_delivery_provider_status(
  session: AsyncSession, provider: str | None, provider_message_id: str | None, status: str, occurred_at: datetime | None, detail: str | None
) -> UUID | None:
  """The delivery the report is on, or None when it is on no tracked one. RpcError 22023 for an unsupported status."""
  return await _apply(session, "invoice_deliveries", provider, provider_message_id, status, occurred_at, detail)


async def apply_invoice_reminder_provider_status(
  session: AsyncSession, provider: str | None, provider_message_id: str | None, status: str, occurred_at: datetime | None, detail: str | None
) -> UUID | None:
  """The same for the sent reminder with that message id."""
  return await _apply(session, "invoice_reminders", provider, provider_message_id, status, occurred_at, detail)


async def apply_invoice_delivery_provider_event(
  session: AsyncSession,
  provider: str | None,
  provider_message_id: str | None,
  status: str,
  occurred_at: datetime | None,
  detail: str | None,
  recipient_addresses: list[str] | None,
) -> UUID | None:
  """apply_invoice_delivery_provider_status, then the same outcome on each To and CC position the report names (`to:<n>`,
  `cc:<n>` in provider_recipient_statuses). BCC and unknown addresses are left out, so the state holds no address."""
  delivery_id = await apply_invoice_delivery_provider_status(session, provider, provider_message_id, status, occurred_at, detail)
  if delivery_id is None or not recipient_addresses:
    return delivery_id
  await session.execute(
    text(f"""
      WITH report AS (SELECT COALESCE(CAST(:at AS timestamptz), now()) AS observed_at),
      position AS (
        SELECT 'to:' || n AS reference, d.to_addresses[n] AS address
          FROM invoice_deliveries d, generate_subscripts(d.to_addresses, 1) AS n WHERE d.id = :id
        UNION ALL
        SELECT 'cc:' || n, d.cc_addresses[n]
          FROM invoice_deliveries d, generate_subscripts(d.cc_addresses, 1) AS n WHERE d.id = :id
      ),
      current AS (
        SELECT p.reference, s.outcome ->> 'status' AS status, CAST(NULLIF(s.outcome ->> 'status_at', '') AS timestamptz) AS status_at
          FROM position p JOIN invoice_deliveries d ON d.id = :id
          CROSS JOIN LATERAL (SELECT d.provider_recipient_statuses -> p.reference AS outcome) s
         WHERE EXISTS (
           SELECT 1 FROM unnest(CAST(:addresses AS text[])) AS named(address)
            WHERE lower(btrim(named.address)) = lower(btrim(p.address)) AND length(btrim(named.address)) BETWEEN 1 AND 320
         )
      ),
      reported AS (
        SELECT jsonb_object_agg(current.reference, jsonb_build_object('status', CAST(:status AS text), 'status_at', report.observed_at)) AS statuses
          FROM current, report
         WHERE :rank > {_RANK_SQL} OR (:rank = {_RANK_SQL} AND (current.status_at IS NULL OR report.observed_at > current.status_at))
      )
      UPDATE invoice_deliveries d SET provider_recipient_statuses = d.provider_recipient_statuses || reported.statuses
        FROM reported WHERE d.id = :id AND reported.statuses IS NOT NULL
    """),
    {"at": occurred_at, "id": delivery_id, "addresses": recipient_addresses, "status": status, "rank": _RANKS[status]},
  )
  return delivery_id
