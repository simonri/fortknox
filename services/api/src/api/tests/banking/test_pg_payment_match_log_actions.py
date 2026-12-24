"""Port of tests/pg/payment-match-log-actions.pg.test.ts (2): the payment_match_log action CHECK
(20260323120000_payment_match_log.sql + 20260813210000_payment_match_log_linked_to_existing_voucher.sql +
20261013160000_payment_match_log_auto_matched.sql).

Locks in Gap F: the code has emitted action = 'linked_to_existing_voucher' since the existing-voucher link paths
shipped, and logMatchEvent is fire-and-forget, so a CHECK that forgot the value would silently drop every
existing-voucher link from the audit trail.
"""

from uuid import UUID

import pytest
from api.tests.fixtures.pg import insert_transaction, refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# The full MatchAction union from lib/invoices/match-log.ts. If a new action is added there, this list (and the CHECK)
# must grow with it.
ACTIONS = [
  "matched",
  "unmatched",
  "auto_suggested",
  "suggestion_cleared",
  "storno_conflict_resolved",
  "linked_to_existing_voucher",
  # The debit of a bank payment order booked its invoice without a person.
  "auto_matched",
]


async def insert_log_row(session: AsyncSession, user_id: UUID, transaction_id: UUID, action: str) -> None:
  await session.execute(
    text("INSERT INTO public.payment_match_log (user_id, transaction_id, action) VALUES (:u, :t, :a)"), {"u": user_id, "t": transaction_id, "a": action}
  )


class TestPaymentMatchLogActionCheck:
  async def test_accepts_every_action_the_code_emits_including_linked_to_existing_voucher_and_auto_matched(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    tx = await insert_transaction(session, s.company_id, s.user_id)
    for action in ACTIONS:
      await insert_log_row(session, s.user_id, tx, action)
    assert await scalar(session, "SELECT count(*)::int FROM public.payment_match_log WHERE transaction_id = :t", t=tx) == len(ACTIONS)

  async def test_still_rejects_unknown_actions(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    tx = await insert_transaction(session, s.company_id, s.user_id)
    async with refused(session, "payment_match_log_action_check"):
      await insert_log_row(session, s.user_id, tx, "not_a_real_action")
