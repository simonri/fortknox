"""Ports of the owner's reopen of a fiscal year closed with a year-end run (migration 20261018120000, crm#1290), three
SECURITY DEFINER functions whose db_objects rows are platform's (python_service):

- `fiscal_year_reopen_snapshot(p_company_id, p_period_id)`: the fail-closed gate snapshot both RPCs read (blockers,
  what the engine reverses, the annual report to supersede, the TIC registry state). Internal, not client-callable.
- `get_fiscal_year_reopen_eligibility(p_company_id, p_period_id, p_user_id)`: the owner-only preview.
- `reopen_closed_fiscal_year(p_company_id, p_period_id, p_confirmed_name, p_confirm_not_adopted, p_user_id)`: the gate
  and the state change. The engine then reverses the bokslut by storno and detaches closing_entry_id.

Each answers the function's jsonb as a dict (uuids and dates as the strings jsonb carried). The functions read
auth.uid(), or p_user_id for the service role; every Fortknox caller is the trusted server path, so `user_id` is the
acting user and is required.
"""

import json
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_PERIOD = text("""
  SELECT id, name, period_start, period_end, is_closed, closed_at, locked_at, closing_entry_id, closed_externally
    FROM fiscal_periods
   WHERE id = :p AND company_id = :c
""")

_SUBMITTED = text("""
  SELECT EXISTS (
    SELECT 1 FROM arsredovisning_submissions s WHERE s.company_id = :c AND s.fiscal_period_id = :p
  ) OR EXISTS (
    SELECT 1 FROM annual_report_versions v
     WHERE v.company_id = :c AND v.fiscal_period_id = :p AND v.status IN ('filed', 'registered')
  )
""")

_SIGNED = text("""
  SELECT EXISTS (
    SELECT 1 FROM arsredovisning_signature_requests r
     WHERE r.company_id = :c AND r.fiscal_period_id = :p AND (r.status = 'signed' OR r.signed_at IS NOT NULL)
  ) OR EXISTS (
    SELECT 1 FROM annual_report_versions v
     WHERE v.company_id = :c AND v.fiscal_period_id = :p AND v.status = 'signed'
  )
""")

_LATER_YEAR_CLOSED = text("""
  SELECT EXISTS (
    SELECT 1 FROM fiscal_periods p
     WHERE p.company_id = :c AND p.period_start > :end AND (p.is_closed OR p.closing_entry_id IS NOT NULL)
  )
""")

_NEXT_BY_CHAIN = text("""
  SELECT id, name, period_start, is_closed, locked_at, opening_balance_entry_id
    FROM fiscal_periods WHERE company_id = :c AND previous_period_id = :p LIMIT 1
""")

_NEXT_BY_DATE = text("""
  SELECT id, name, period_start, is_closed, locked_at, opening_balance_entry_id
    FROM fiscal_periods WHERE company_id = :c AND period_start = CAST(:end AS date) + 1 LIMIT 1
""")

_REGISTRY = text(r"""
  WITH c AS (
    SELECT tic_snapshot, tic_snapshot_fetched_at,
           right(regexp_replace(coalesce(org_number, ''), '\D', '', 'g'), 10) AS org_digits,
           right(regexp_replace(coalesce(tic_snapshot ->> 'orgNumber', ''), '\D', '', 'g'), 10) AS snap_digits,
           tic_snapshot -> 'financialReports' AS reports
      FROM companies WHERE id = :c
  )
  SELECT (
           c.tic_snapshot IS NULL
           OR jsonb_typeof(c.tic_snapshot) IS DISTINCT FROM 'object'
           OR c.tic_snapshot_fetched_at IS NULL
           OR c.tic_snapshot_fetched_at < now() - interval '7 days'
           OR length(c.org_digits) <> 10
           OR c.snap_digits IS DISTINCT FROM c.org_digits
           OR jsonb_typeof(c.reports) IS DISTINCT FROM 'array'
           OR (c.tic_snapshot ->> 'financialReportsComplete') IS DISTINCT FROM 'true'
           OR EXISTS (
             SELECT 1 FROM jsonb_array_elements(c.reports) r
              WHERE jsonb_typeof(r) IS DISTINCT FROM 'object'
                 OR coalesce(r ->> 'periodEnd', '') !~ '^\d{4}-\d{2}-\d{2}'
           )
         ) AS unavailable,
         to_jsonb(c.tic_snapshot_fetched_at) AS fetched_at,
         CASE WHEN jsonb_typeof(c.reports) = 'array' THEN jsonb_array_length(c.reports) END AS reports
    FROM c
""")

_REGISTERED = text("""
  SELECT EXISTS (
    SELECT 1 FROM companies c, jsonb_array_elements(c.tic_snapshot -> 'financialReports') r
     WHERE c.id = :c
       AND (r ->> 'isInterimReport') IS DISTINCT FROM 'true'
       AND left(r ->> 'periodEnd', 10)::date >= :end
  )
""")

# What the engine reverses, in order. Posted rows only, so a resumed reopen lists what is still left. Order: the next
# year's omföring and IB first, then the closing entry, then the revaluation the year-end posted before it.
_ENTRIES = text("""
  SELECT coalesce(
           jsonb_agg(
             jsonb_build_object(
               'id', x.id,
               'kind', x.kind,
               'voucher_series', x.voucher_series,
               'voucher_number', x.voucher_number,
               'entry_date', x.entry_date,
               'fiscal_period_id', x.fiscal_period_id
             )
             ORDER BY x.ord, x.voucher_number
           ),
           '[]'::jsonb
         )
    FROM (
      SELECT je.id, je.voucher_series, je.voucher_number, je.entry_date, je.fiscal_period_id,
             CASE WHEN je.id = CAST(:closing AS uuid) THEN 'closing_entry' ELSE je.source_type END AS kind,
             CASE
               WHEN je.source_type = 'result_appropriation' THEN 1
               WHEN je.source_type = 'opening_balance' THEN 2
               WHEN je.id = CAST(:closing AS uuid) THEN 3
               ELSE 4
             END AS ord
        FROM journal_entries je
       WHERE je.company_id = :c
         AND je.status = 'posted'
         AND (
           je.id = CAST(:closing AS uuid)
           OR (je.fiscal_period_id = :p AND je.source_type = 'currency_revaluation')
           OR (CAST(:next AS uuid) IS NOT NULL AND je.fiscal_period_id = CAST(:next AS uuid)
               AND je.source_type IN ('opening_balance', 'result_appropriation'))
         )
    ) x
""")

_ANNUAL_REPORT = text("""
  SELECT
    (SELECT count(*)::int FROM annual_report_versions v
      WHERE v.company_id = :c AND v.fiscal_period_id = :p AND v.status = 'ready_for_signature') AS versions,
    (SELECT count(*)::int FROM arsredovisning_signature_requests r
      WHERE r.company_id = :c AND r.fiscal_period_id = :p AND r.status = 'pending' AND r.signed_at IS NULL) AS pending,
    (SELECT n.agm_date FROM arsredovisning_narratives n
      WHERE n.company_id = :c AND n.fiscal_period_id = :p LIMIT 1) AS agm_date
""")

_CALLER_ROLE = text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u")

_FORBIDDEN = {"ok": False, "code": "FISCAL_YEAR_REOPEN_FORBIDDEN"}
_NOT_FOUND = {"ok": False, "code": "FISCAL_YEAR_REOPEN_NOT_FOUND"}


def _iso(value: date | None) -> str | None:
  return None if value is None else value.isoformat()


def _id(value: UUID | None) -> str | None:
  return None if value is None else str(value)


async def fiscal_year_reopen_snapshot(session: AsyncSession, company_id: UUID, period_id: UUID) -> dict[str, Any]:
  """The internal fail-closed gate snapshot for reopen_closed_fiscal_year."""
  ids = {"c": company_id, "p": period_id}
  period = (await session.execute(_PERIOD, ids)).one_or_none()
  if period is None:
    return dict(_NOT_FOUND)

  blockers: list[dict[str, Any]] = []
  # What was closed, and how. A klarmarkerad year has its own undo (reopenExternallyClosedPeriod); a year with no
  # closing entry has no bokslut to reverse.
  if period.closing_entry_id is None:
    if period.is_closed and period.closed_externally:
      blockers.append({"code": "closed_externally"})
    else:
      blockers.append({"code": "not_closed_with_bokslut"})

  # The årsredovisning's legal acts.
  if (await session.execute(_SUBMITTED, ids)).scalar_one():
    blockers.append({"code": "annual_report_submitted"})
  if (await session.execute(_SIGNED, ids)).scalar_one():
    blockers.append({"code": "annual_report_signed"})

  # A later year closed (or mid-close) was built on this year's UB.
  if (await session.execute(_LATER_YEAR_CLOSED, {"c": company_id, "end": period.period_end})).scalar_one():
    blockers.append({"code": "later_year_closed"})

  # The next year: by chain, else the day after (as findNextPeriod).
  next_period = (await session.execute(_NEXT_BY_CHAIN, ids)).first()
  if next_period is None:
    next_period = (await session.execute(_NEXT_BY_DATE, {"c": company_id, "end": period.period_end})).first()

  if next_period is not None and next_period.locked_at is not None and not next_period.is_closed:
    blockers.append({"code": "next_year_locked", "name": next_period.name})

  lock_through = (
    await session.execute(text("SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = :c"), {"c": company_id})
  ).scalar_one_or_none()
  if lock_through is not None and lock_through >= period.period_end:
    blockers.append({"code": "company_lock_date", "date": lock_through.isoformat()})

  # Bolagsverket, as the TIC snapshot recorded it. Fail closed on anything we cannot read with confidence.
  registry = (await session.execute(_REGISTRY, {"c": company_id})).one()
  if registry.unavailable is not False:
    blockers.append({"code": "registry_unavailable"})
  elif (await session.execute(_REGISTERED, {"c": company_id, "end": period.period_end})).scalar_one():
    blockers.append({"code": "annual_report_registered"})

  next_id = next_period.id if next_period is not None else None
  entries = (await session.execute(_ENTRIES, {**ids, "closing": _id(period.closing_entry_id), "next": _id(next_id)})).scalar_one()
  annual_report = (await session.execute(_ANNUAL_REPORT, ids)).one()

  return {
    "ok": True,
    "eligible": len(blockers) == 0,
    "blockers": blockers,
    "resume": period.closing_entry_id is not None and not period.is_closed,
    "period": {
      "id": str(period.id),
      "name": period.name,
      "period_start": _iso(period.period_start),
      "period_end": _iso(period.period_end),
      "closing_entry_id": _id(period.closing_entry_id),
    },
    "next_period": None if next_period is None else {"id": str(next_period.id), "name": next_period.name},
    "entries": entries,
    "annual_report": {
      "versions_to_supersede": annual_report.versions,
      "pending_signatures": annual_report.pending,
      "agm_date": _iso(annual_report.agm_date),
    },
    "registry": {"fetched_at": registry.fetched_at, "reports": registry.reports},
  }


async def _is_owner(session: AsyncSession, company_id: UUID, user_id: UUID) -> bool:
  return (await session.execute(_CALLER_ROLE, {"c": company_id, "u": user_id})).scalar_one_or_none() == "owner"


async def get_fiscal_year_reopen_eligibility(session: AsyncSession, company_id: UUID, period_id: UUID, user_id: UUID) -> dict[str, Any]:
  """Owner-only preview for reopen_closed_fiscal_year."""
  if not await _is_owner(session, company_id, user_id):
    return dict(_FORBIDDEN)
  return await fiscal_year_reopen_snapshot(session, company_id, period_id)


async def reopen_closed_fiscal_year(
  session: AsyncSession, company_id: UUID, period_id: UUID, confirmed_name: str | None, confirm_not_adopted: bool | None, user_id: UUID
) -> dict[str, Any]:
  """Owner-only reopen of a fiscal year closed with a year-end run, while its årsredovisning has no legal weight (no
  submission, no signature, not registered at Bolagsverket per a fresh TIC snapshot). Supersedes a
  ready_for_signature version, opens and unlocks the year, resets the next year's continuity flag and writes the
  confirmation to audit_log."""
  if not await _is_owner(session, company_id, user_id):
    return dict(_FORBIDDEN)

  ids = {"c": company_id, "p": period_id}
  # Serialize against lock/close/year-end on the same year, and against a signature landing between the check and
  # the supersede.
  period = (
    await session.execute(
      text("""
        SELECT id, name, period_start, period_end, is_closed, closed_at, locked_at, closing_entry_id
          FROM fiscal_periods WHERE id = :p AND company_id = :c FOR UPDATE
      """),
      ids,
    )
  ).one_or_none()
  if period is None:
    return dict(_NOT_FOUND)

  await session.execute(text("SELECT 1 FROM annual_report_versions WHERE company_id = :c AND fiscal_period_id = :p FOR UPDATE"), ids)
  await session.execute(text("SELECT 1 FROM arsredovisning_signature_requests WHERE company_id = :c AND fiscal_period_id = :p FOR UPDATE"), ids)

  snapshot = await fiscal_year_reopen_snapshot(session, company_id, period_id)
  if not snapshot["ok"]:
    return snapshot
  if not snapshot["eligible"]:
    return {"ok": False, "code": "FISCAL_YEAR_REOPEN_INELIGIBLE", "blockers": snapshot["blockers"]}

  if confirm_not_adopted is not True:
    return {"ok": False, "code": "FISCAL_YEAR_REOPEN_CONFIRMATION_REQUIRED"}
  if (confirmed_name or "").strip(" ") != period.name.strip(" "):
    return {"ok": False, "code": "FISCAL_YEAR_REOPEN_CONFIRMATION_MISMATCH"}

  # The unsigned report and its open signature slots are void: the numbers they show are about to change. Same
  # transition as re-finalizing; the rows stay as history. Requests are not marked declined (that records a board
  # member refusing to sign); a superseded version cannot be signed (enforce_annual_report_signature_version_state).
  voided = [
    str(row[0])
    for row in await session.execute(
      text("""
        SELECT r.id FROM arsredovisning_signature_requests r
          JOIN annual_report_versions v ON v.id = r.annual_report_version_id
         WHERE r.company_id = :c AND r.fiscal_period_id = :p
           AND r.status = 'pending' AND r.signed_at IS NULL AND v.status = 'ready_for_signature'
      """),
      ids,
    )
  ]
  superseded = [
    str(row[0])
    for row in await session.execute(
      text("""
        UPDATE annual_report_versions SET status = 'superseded'
         WHERE company_id = :c AND fiscal_period_id = :p AND status = 'ready_for_signature'
        RETURNING id
      """),
      ids,
    )
  ]

  # Open and unlock the year. closing_entry_id stays until the engine has posted its storno: the immutability
  # trigger only lets it go then.
  await session.execute(
    text("""
      UPDATE fiscal_periods SET is_closed = false, closed_at = NULL, locked_at = NULL
       WHERE id = :p AND company_id = :c AND (is_closed OR locked_at IS NOT NULL)
    """),
    ids,
  )

  next_period = snapshot["next_period"]
  next_id = next_period["id"] if next_period and next_period.get("id") else None
  if next_id is not None:
    await session.execute(text("UPDATE fiscal_periods SET continuity_verified = NULL WHERE id = :n AND company_id = :c"), {"n": next_id, "c": company_id})

  old_state = {
    "is_closed": period.is_closed,
    "closed_at": period.closed_at,
    "locked_at": period.locked_at,
    "closing_entry_id": _id(period.closing_entry_id),
  }
  new_state = {
    "is_closed": False,
    "closed_at": None,
    "locked_at": None,
    "resumed": snapshot["resume"],
    "entries_to_reverse": snapshot["entries"],
    "superseded_annual_report_version_ids": superseded,
    "voided_signature_request_ids": voided,
    "confirmation": {"confirmed_name": confirmed_name, "annual_report_not_signed_adopted_or_filed": True},
    "registry": snapshot["registry"],
  }
  await session.execute(
    text("""
      INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, actor_id, old_state, new_state, description)
      VALUES (
        :u, :c, 'UPDATE', 'fiscal_periods', :p, :u,
        jsonb_build_object(
          'is_closed', CAST(:old_is_closed AS boolean),
          'closed_at', CAST(:old_closed_at AS timestamptz),
          'locked_at', CAST(:old_locked_at AS timestamptz),
          'closing_entry_id', CAST(:old_closing AS uuid)
        ),
        CAST(:new_state AS jsonb),
        'Fiscal year reopened by the owner: ' || :name || ' (' || CAST(:start AS date) || ' to ' || CAST(:end AS date)
          || '). The owner confirmed the årsredovisning was not signed, adopted at a stämma or filed; '
          || 'the year-end closing is reversed by storno, nothing is deleted.'
      )
    """),
    {
      "u": user_id,
      **ids,
      "old_is_closed": old_state["is_closed"],
      "old_closed_at": old_state["closed_at"],
      "old_locked_at": old_state["locked_at"],
      "old_closing": old_state["closing_entry_id"],
      "new_state": json.dumps(new_state),
      "name": period.name,
      "start": period.period_start,
      "end": period.period_end,
    },
  )

  return {
    "ok": True,
    "period_name": period.name,
    "resumed": snapshot["resume"],
    "closing_entry_id": _id(period.closing_entry_id),
    "entries": snapshot["entries"],
    "next_period_id": next_id,
    "superseded_version_ids": superseded,
    "voided_signature_request_ids": voided,
  }
