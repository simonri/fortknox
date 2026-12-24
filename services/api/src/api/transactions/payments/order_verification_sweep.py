"""The daily look at every company's verification (know your customer) at the payment provider: the renewal nudge's source (port of
src/lib/payments/orders/verification-sweep.ts).

Runs inside the payment status cron (every 15 minutes) and refreshes the records nobody has asked about for a day, a bounded number per
run, so a company that verified once and then paid without opening the dialog still gets a fresh valid_until on file. The worklist
(category payments_verification_renewal) derives its "Förnya verifieringen för betalningar" row from that record: once valid_until is
within 30 days the row appears, and it leaves when the renewal lands. Nothing is mailed: no template exists for a provider-side renewal,
and the Att göra row is the channel every other renewal (bank consent aside) uses.

A company whose payments door is closed (plan lapsed, pilot narrowed) is skipped, not refreshed: the record keeps its last answer.

Each refresh is a call to the provider, so the sweep asks the run's budget (api.common.run_budget) before each one; a record it does not
reach keeps the oldest answer and is first in the next run.
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.run_budget import UNLIMITED_RUN, RunBudget
from api.transactions.bank_feed_cron import SessionFactory
from api.transactions.operation_context import OperationContext
from api.transactions.payments import initiation_provider, order_switched_on
from api.transactions.payments.initiation_provider import PaymentProviderError
from api.transactions.payments.order_availability import company_party, refresh_company_verification
from api.transactions.payments.order_release import keep_written
from api.transactions.payments.order_verification_record import read_verification_record
from api.transactions.payments.order_verification_state import RENEWAL_DUE_STATES, derive_verification_state

VERIFICATION_SWEEP_AFTER = timedelta(hours=24)
"""A record checked more recently than this is left alone."""
VERIFICATION_SWEEP_LIMIT = 50
"""Records refreshed per run; the oldest answers first, so nothing starves."""

_NOBODY = UUID(int=0)
"""The sweep acts for no person; the payments door asks only about the company."""


async def sweep_payment_verifications(sessions: SessionFactory, log: Any, now: datetime | None = None, budget: RunBudget = UNLIMITED_RUN) -> dict[str, Any]:
  """sweepPaymentVerifications: `considered`, records older than a day looked at; `refreshed`, provider answers written; `renewalDue`,
  companies whose verification is expiring or expired after the refresh (the worklist row shows); `skipped` {doorClosed, noOrgNumber};
  `deferred`, records the budget left for the next run; `errors`; `noProvider` True when no payments provider is registered and nothing
  was asked."""
  result: dict[str, Any] = {"considered": 0, "refreshed": 0, "renewalDue": 0, "skipped": {"doorClosed": 0, "noOrgNumber": 0}, "deferred": 0, "errors": 0}
  if not await initiation_provider.has_payment_initiation_providers():
    return {**result, "noProvider": True}
  now = now or datetime.now(UTC)
  async with sessions() as session:
    companies = (
      await session.scalars(
        text("""
          SELECT company_id FROM company_payment_verifications WHERE checked_at IS NULL OR checked_at < :before
           ORDER BY checked_at NULLS FIRST LIMIT :cap
        """),
        {"before": now - VERIFICATION_SWEEP_AFTER, "cap": VERIFICATION_SWEEP_LIMIT},
      )
    ).all()

  for index, company_id in enumerate(companies):
    if not budget.allows():
      result["deferred"] = len(companies) - index
      break
    result["considered"] += 1
    try:
      async with sessions() as session:
        await _refresh(session, company_id, log, now, result)
    except Exception as error:
      result["errors"] += 1
      log.warning(
        "payments verification sweep failed for one company",
        companyId=str(company_id),
        code=error.code if isinstance(error, PaymentProviderError) else "UNEXPECTED_ERROR",
      )
  return result


async def _refresh(session: AsyncSession, company_id: UUID, log: Any, now: datetime, result: dict[str, Any]) -> None:
  door = await order_switched_on.open_payments_door(OperationContext(session=session, company_id=company_id, user_id=_NOBODY, log=log))
  if not door["ok"]:
    result["skipped"]["doorClosed"] += 1
    return
  party = await company_party(session, company_id)
  if party is None:
    result["skipped"]["noOrgNumber"] += 1
    return
  # No transaction stays open while the provider answers.
  await keep_written(session)
  await refresh_company_verification(session, door["provider"], party, now)
  await keep_written(session)
  result["refreshed"] += 1
  fresh = await read_verification_record(session, company_id)
  if derive_verification_state(fresh, now)["state"] in RENEWAL_DUE_STATES:
    result["renewalDue"] += 1
