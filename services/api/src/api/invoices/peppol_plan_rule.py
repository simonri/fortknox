"""src/lib/invoices/peppol-plan-rule.ts: Peppol access follows the company's plan.

A company that can be a Peppol participant (an organisationsnummer and a name, never a sole trader's personnummer) and
pays gets Peppol the moment it asks: sending, capped at PEPPOL_MONTHLY_SENDS transmissions a calendar month, and
receiving when it chose to. A company that does not pay keeps its request, is told that Peppol needs a paid plan, and is
switched on by the first run after it starts paying.

A company whose plan ends is paused, not removed: its row goes back to `requested` with `disabled_at` stamped, the
inbound cron withdraws its receiving id (withdraw_revoked_peppol_registrations reads any status but `enabled` as
revoked), and paying again switches it back on with the cap and receiving choice it had. A row the operators set to
`disabled` is never touched.

Applied in two places: right after a request (request_peppol_access_for_company) and on every inbound cron run, every ten
minutes, which catches a plan that starts or ends, an agreement granted by hand, and requests made before the rule
existed.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.companies import capabilities
from api.companies.capabilities import CAPABILITY
from api.invoices.peppol_registration import prepare_peppol_participant

# Transmissions a paying company may send per calendar month (Europe/Stockholm).
PEPPOL_MONTHLY_SENDS = 10

# `enabled_by` on a row this rule switched on; the daily report finds them by it.
PEPPOL_PLAN_RULE_ACTOR = "automatic: paid plan"

# How a request made before the receiving choice had a column carried it: as a marker in the note. Read so those
# requests get what they asked for.
_LEGACY_RECEIVING_MARKER = "[vill ta emot e-fakturor]"


async def peppol_paid_company_ids(session: AsyncSession, company_ids: Sequence[UUID | str]) -> set[str]:
  """Which of these companies pay: an unexpired grant that is not the seeded 30-day trial. That is a Stripe subscription
  (active, past due, or trialing with a card on file), a manual or comp grant, or a byrå agreement on the company's
  team. Archived companies never count. Every transmission costs per document, so the trial does not open Peppol, the
  same way it does not open bank payments. email_send stands for the plan: every paid source grants it with the other
  paid keys, and no company switch turns it off."""
  return await capabilities.get_company_ids_with_capability(session, [str(c) for c in company_ids], CAPABILITY.email_send, exclude_trial=True)


async def peppol_company_pays(session: AsyncSession, company_id: UUID | str) -> bool:
  """Whether one company pays, as peppol_paid_company_ids decides it."""
  return str(company_id) in await peppol_paid_company_ids(session, [company_id])


@dataclass(slots=True)
class PeppolPlanRuleResult:
  enabled: list[str] = field(default_factory=list)
  paused: list[str] = field(default_factory=list)
  # {company_id, reason} of each write that failed.
  failed: list[dict[str, str]] = field(default_factory=list)


async def _read_rule_rows(session: AsyncSession, company_ids: Sequence[UUID | str] | None) -> list[dict[str, Any]]:
  only = "" if company_ids is None else "AND company_id = ANY(CAST(:ids AS uuid[]))"
  try:
    rows = await session.execute(
      text(f"""
        SELECT company_id::text AS company_id, status, max_sends, receive_enabled, request_note, enabled_at FROM peppol_access
         WHERE status IN ('requested', 'enabled') {only} ORDER BY company_id
      """),
      {} if company_ids is None else {"ids": [str(c) for c in company_ids]},
    )
  except DBAPIError as e:
    raise RuntimeError(f"Failed to read Peppol access: {pg_error_message(e)}") from e
  return [dict(row) for row in rows.mappings()]


async def _participant_company_ids(session: AsyncSession, company_ids: Sequence[str]) -> set[str]:
  """The companies that can be a Peppol participant, as the registration itself decides it."""
  try:
    rows = await session.execute(
      text("""
        SELECT company_id::text AS company_id, org_number, company_name, vat_number, city, country, entity_type, is_sandbox
          FROM company_settings WHERE company_id = ANY(CAST(:ids AS uuid[]))
      """),
      {"ids": list(company_ids)},
    )
  except DBAPIError as e:
    raise RuntimeError(f"Failed to read company settings: {pg_error_message(e)}") from e
  return {row["company_id"] for row in rows.mappings() if not row["is_sandbox"] and prepare_peppol_participant(row).ok}


def _wants_receiving(row: dict[str, Any]) -> bool:
  """A row that was on before (paused, now paying again) keeps the receiving choice it had, an operator's send-only grant
  included; only a first switch-on reads the legacy marker."""
  if row["enabled_at"] is not None:
    return row["receive_enabled"]
  return row["receive_enabled"] or _LEGACY_RECEIVING_MARKER in (row["request_note"] or "")


async def _guarded_update(session: AsyncSession, result: PeppolPlanRuleResult, done: list[str], company_id: str, read_status: str, **values: Any) -> None:
  """One row's write, guarded on the status it was read with. In a savepoint: each write was a request of its own in
  Accounted, so a refused one leaves the others in place."""
  assignments = ", ".join(f"{column} = :{column}" for column in values)
  try:
    async with session.begin_nested():
      written = (
        await session.execute(
          text(f"UPDATE peppol_access SET {assignments} WHERE company_id = CAST(:company_id AS uuid) AND status = :read_status RETURNING company_id"),
          {**values, "company_id": company_id, "read_status": read_status},
        )
      ).all()
  except DBAPIError as e:
    result.failed.append({"company_id": company_id, "reason": pg_error_message(e)})
    return
  if written:
    done.append(company_id)


async def apply_peppol_plan_rule(
  session: AsyncSession, *, company_ids: Sequence[UUID | str] | None = None, now: datetime | None = None
) -> PeppolPlanRuleResult:
  """Apply the rule to these companies' rows, or to every open row when no ids are given. Each write is guarded on the
  status it read, so an operator's change in between wins. A failed write is reported and the rest go on; the next run
  tries it again."""
  result = PeppolPlanRuleResult()
  rows = await _read_rule_rows(session, company_ids)
  if not rows:
    return result

  paid = await peppol_paid_company_ids(session, [row["company_id"] for row in rows])
  waiting = [row for row in rows if row["status"] == "requested" and row["company_id"] in paid]
  lapsed = [row for row in rows if row["status"] == "enabled" and row["company_id"] not in paid]
  participants = await _participant_company_ids(session, [row["company_id"] for row in waiting]) if waiting else set()
  at = now or datetime.now(UTC)

  for row in waiting:
    if row["company_id"] not in participants:
      continue
    # A first switch-on gets the standard cap; a paused company comes back with the cap it had, an operator's unlimited
    # (null) included.
    cap = {"max_sends": row["max_sends"] if row["max_sends"] is not None else PEPPOL_MONTHLY_SENDS} if row["enabled_at"] is None else {}
    await _guarded_update(
      session,
      result,
      result.enabled,
      row["company_id"],
      "requested",
      status="enabled",
      enabled_at=at,
      enabled_by=PEPPOL_PLAN_RULE_ACTOR,
      disabled_at=None,
      receive_enabled=_wants_receiving(row),
      **cap,
    )

  for row in lapsed:
    await _guarded_update(session, result, result.paused, row["company_id"], "enabled", status="requested", disabled_at=at)
  return result
