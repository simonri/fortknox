"""Omföring av föregående års resultat at new-year open (port of lib/core/bookkeeping/result-appropriation-service.ts,
whole, at the f55bc8614 pin since bookkeeping.delta.24; ported early by bookkeeping.api.01 for the year-end service).

Moves the prior year's result off the form's "årets resultat" account (AB 2099, ideell förening 2069) onto the carry
account (2098 / 2068) as a SEPARATE verifikat in the new period, so the IB entry stays a faithful mirror of the
prior UB (the continuity check reads IB only from the opening_balance entry).

The entry goes through the posting port; `posting` is what the close's door saw, read only while POSTING_EVENTS is on.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import posting_port
from api.bookkeeping.period_service import fetch_period, find_next_period
from api.bookkeeping.prior_result import ORE_TOLERANCE, PriorResultCarry, carry_after_dispositions, prior_result_carry
from api.bookkeeping.year_end_business_events import result_appropriation_business_event
from api.common.dates import add_days_iso
from api.companies.entity_type import EntityType, resolve_company_entity_type, result_closing_accounts
from api.money import round_ore_double

log = structlog.get_logger("result-appropriation-service")

# Årets resultat (current-year result, aktiebolag).
RESULT_ACCOUNT = "2099"
# Vinst eller förlust från föregående år.
PRIOR_RESULT_ACCOUNT = "2098"

type ResultAppropriationTarget = Literal["carry", "retained"]
"""Where the omföring moves last year's result: the form's carry account (AB 2098), as the year-end close books it, or
its balanserat resultat (AB 2091), where an imported SIE file's #IB can already carry it (sie-result-transfer.ts)."""

type Posting = Callable[[], dict[str, Any]]
"""What the close's door saw (its link basis), for the posting port's business event."""


@dataclass
class ResultAppropriationPlan:
  period_id: str
  period_name: str
  # entry_date for the omföring: the new period's first day.
  period_start: str
  result_account: str
  # Where last year's result is carried (AB 2098, ideell förening 2068), or balanserat resultat (AB 2091) for a plan
  # asked for the "retained" target.
  prior_result_account: str
  # Amount carried, credit-positive (a profit is > 0, a loss is < 0).
  net: float
  # Absolute, öre-rounded amount that moves between the two accounts.
  amount: float
  direction: Literal["profit", "loss"]
  lines: list[dict[str, Any]]


async def _entity_type(session: AsyncSession, company_id: UUID | str) -> EntityType:
  """company_settings.entity_type (`.maybeSingle()`, its error unread) resolved like every booking path."""
  try:
    async with session.begin_nested():
      hint = (await session.execute(text("SELECT entity_type FROM company_settings WHERE company_id = :c"), {"c": str(company_id)})).scalars().all()
  except DBAPIError:
    hint = []
  return await resolve_company_entity_type(session, company_id, hint[0] if len(hint) == 1 else None)


def _omforing_for(carry: PriorResultCarry, to: ResultAppropriationTarget = "carry") -> dict[str, Any]:
  """The omföring that moves `carry.remaining` (non-zero) off the result account onto the carry account, or onto
  balanserat resultat when `to` is "retained"."""
  result_account = carry.result_account
  prior_result_account = carry.retained_account if to == "retained" else carry.prior_result_account
  net = carry.remaining
  amount = round_ore_double(abs(net))
  if net > 0:
    # Profit: move the credit balance off the result account onto the carry.
    lines = [
      {"account_number": result_account, "debit_amount": amount, "credit_amount": 0, "line_description": "Omföring av föregående års resultat"},
      {"account_number": prior_result_account, "debit_amount": 0, "credit_amount": amount, "line_description": "Föregående års resultat"},
    ]
  else:
    # Loss: move the debit balance off the result account onto the carry.
    lines = [
      {"account_number": prior_result_account, "debit_amount": amount, "credit_amount": 0, "line_description": "Föregående års resultat"},
      {"account_number": result_account, "debit_amount": 0, "credit_amount": amount, "line_description": "Omföring av föregående års resultat"},
    ]
  return {
    "result_account": result_account,
    "prior_result_account": prior_result_account,
    "net": net,
    "amount": amount,
    "direction": "profit" if net > 0 else "loss",
    "lines": lines,
  }


async def _has_live_appropriation(session: AsyncSession, company_id: UUID | str, period_id: str) -> bool:
  """Whether the period already has a POSTED omföring (a reversed one must not block the re-run). `.limit(1)
  .maybeSingle()`, its error unread."""
  try:
    async with session.begin_nested():
      found = (
        await session.execute(
          text("""
            SELECT id FROM journal_entries
             WHERE company_id = :c AND fiscal_period_id = CAST(:p AS text)::uuid AND source_type = 'result_appropriation' AND status = 'posted'
             LIMIT 1
          """),
          {"c": str(company_id), "p": str(period_id)},
        )
      ).first()
  except DBAPIError:
    return False
  return found is not None


async def plan_result_appropriation(
  session: AsyncSession, company_id: UUID | str, period_id: str, *, to: ResultAppropriationTarget = "carry"
) -> ResultAppropriationPlan | None:
  """Read-only computation of the year-open omföring, or None when there is nothing to do: a form without a carry
  account, a live omföring already in the period, or nothing still carried (see prior_result_carry). `to`
  names the account it moves to; the amount never depends on it."""
  entity_type = await _entity_type(session, company_id)
  accounts = result_closing_accounts(entity_type)
  if not accounts["priorYearCarry"]:
    return None

  if await _has_live_appropriation(session, company_id, period_id):
    return None

  period = await fetch_period(session, company_id, period_id)
  if period is None:
    raise ValueError("Fiscal period not found")

  carry = await prior_result_carry(
    session,
    company_id,
    {"id": period_id, "period_start": period["period_start"], "name": period["name"], "opening_balance_entry_id": period["opening_balance_entry_id"]},
    entity_type,
  )
  if carry is None or carry.remaining == 0:
    if carry is not None and carry.ib_net != 0:
      log.info(
        "Prior result already disposed; no automatic omföring",
        operation="result_appropriation.skip_disposed",
        companyId=str(company_id),
        entityType="fiscal_period",
        entityId=str(period_id),
        vouchers=carry.moved_by,
      )
    return None

  return ResultAppropriationPlan(period_id=str(period_id), period_name=period["name"], period_start=period["period_start"], **_omforing_for(carry, to))


async def preview_result_appropriation(
  session: AsyncSession, company_id: UUID | str, *, period_id: str, period_end: str, entity_type: EntityType, projected_ib_net: float
) -> dict[str, Any] | None:
  """The omföring the year-end close will book in the next period (ResultAppropriationPreview: from_account,
  to_account, direction, entry_date, amount, skipped_reason, disposed_by), disclosed before the close. None for
  forms without a carry account and when there is nothing to move."""
  accounts = result_closing_accounts(entity_type)
  if not accounts["priorYearCarry"] or abs(projected_ib_net) < ORE_TOLERANCE:
    return None

  next_period = await find_next_period(session, company_id, period_id)
  base = {
    "from_account": accounts["closing"],
    "to_account": accounts["priorYearCarry"],
    "direction": "profit" if projected_ib_net > 0 else "loss",
    # The close creates a missing next period starting the day after this one.
    "entry_date": next_period["period_start"] if next_period is not None else add_days_iso(period_end, 1),
  }
  if next_period is not None and await _has_live_appropriation(session, company_id, next_period["id"]):
    return {**base, "amount": 0, "skipped_reason": "already_booked", "disposed_by": []}

  carry = await carry_after_dispositions(session, company_id, next_period["id"] if next_period is not None else None, entity_type, projected_ib_net)
  if carry is None or carry.ib_net == 0:
    return None
  if carry.remaining == 0:
    return {**base, "amount": 0, "skipped_reason": "already_disposed", "disposed_by": carry.moved_by}
  return {**base, "amount": _omforing_for(carry)["amount"], "skipped_reason": None, "disposed_by": carry.moved_by}


async def generate_result_appropriation(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, period_id: str, posting: Posting | None = None
) -> dict[str, Any] | None:
  """Post the year-open omföring as its own verifikat; None when plan_result_appropriation finds nothing to do."""
  plan = await plan_result_appropriation(session, company_id, period_id)
  if plan is None:
    return None
  return await post_result_appropriation(session, company_id, user_id, plan, posting)


async def post_result_appropriation(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, plan: ResultAppropriationPlan, posting: Posting | None = None
) -> dict[str, Any]:
  """Post a plan from plan_result_appropriation as its own verifikat (source_type result_appropriation, in the company's
  series for it), dated the period's first day. The close posts through generate_result_appropriation; an SIE import
  posts one it has first held against the file's #IB."""
  entry = await posting_port.post_journal_entry(
    session,
    company_id,
    user_id,
    event=lambda: result_appropriation_business_event(
      fiscal_period_id=plan.period_id,
      period_start=plan.period_start,
      amount=plan.amount,
      link_basis=posting().get("linkBasis") if posting is not None else None,
    ),
    input_={
      "fiscal_period_id": plan.period_id,
      "entry_date": plan.period_start,
      "description": f"Omföring av föregående års resultat ({plan.result_account} → {plan.prior_result_account})",
      "source_type": "result_appropriation",
      "lines": plan.lines,
    },
  )
  log.info(
    "Posted result appropriation omföring",
    operation="result_appropriation.post",
    companyId=str(company_id),
    entityType="journal_entry",
    entityId=entry["id"],
    amount=plan.amount,
    direction=plan.direction,
  )
  return entry
