"""Port of tests/pg/payment-failed-notification.pg.test.ts (migration 20261031224300): the notification_log claim behind the mail
when the bank rejects a payment or it fails, through the claim and settle writes of
api.transactions.payments.order_outcome_notify. One claim per person and payment, so two runs (or two overlapping ones) never mail
twice; other people about the same payment, and other types, are not constrained.
"""

from uuid import UUID, uuid4

import pytest
from api.tests.banking.enable_banking_harness import RecordingLog
from api.tests.fixtures.pg import refused, seed_company
from api.transactions.payments.order_outcome_notify import _claim_notice, _settle_claims
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def log_notice(session: AsyncSession, user_id: UUID, company_id: UUID, reference_id: UUID, notification_type: str) -> None:
  await session.execute(
    text("""
      INSERT INTO notification_log (user_id, company_id, notification_type, reference_id, days_before, delivery_status)
      VALUES (:u, :c, :t, :r, 0, 'pending')
    """),
    {"u": user_id, "c": company_id, "t": notification_type, "r": reference_id},
  )


async def logged(session: AsyncSession, user_id: UUID, notification_type: str) -> list[tuple[UUID, str]]:
  rows = await session.execute(
    text("SELECT reference_id, delivery_status FROM notification_log WHERE user_id = :u AND notification_type = :t"), {"u": user_id, "t": notification_type}
  )
  return [(row.reference_id, row.delivery_status) for row in rows]


class TestPaymentFailedClaims:
  async def test_admits_the_type_and_refuses_a_second_claim_for_the_same_person_and_payment(self, session: AsyncSession) -> None:
    seeded, order_id = await seed_company(session), uuid4()
    assert await _claim_notice(session, seeded.company_id, seeded.user_id, order_id) == "won"
    async with refused(session, "idx_notification_log_payment_failed_dedup") as refusal:
      await log_notice(session, seeded.user_id, seeded.company_id, order_id, "payment_failed")
    assert refusal.sqlstate == "23505"
    assert await _claim_notice(session, seeded.company_id, seeded.user_id, order_id) == "taken"
    assert await logged(session, seeded.user_id, "payment_failed") == [(order_id, "pending")]

  async def test_lets_every_other_person_behind_the_payment_be_told_and_the_same_person_about_another_payment(self, session: AsyncSession) -> None:
    seeded, signer, order_id = await seed_company(session), (await seed_company(session)).user_id, uuid4()
    assert await _claim_notice(session, seeded.company_id, seeded.user_id, order_id) == "won"
    assert await _claim_notice(session, seeded.company_id, signer, order_id) == "won"
    assert await _claim_notice(session, seeded.company_id, seeded.user_id, uuid4()) == "won"

  async def test_leaves_the_other_types_as_they_were_reminder_steps_may_log_one_reference_many_times(self, session: AsyncSession) -> None:
    seeded, invoice_id = await seed_company(session), uuid4()
    for _ in range(2):
      await log_notice(session, seeded.user_id, seeded.company_id, invoice_id, "invoice_due")
    assert await logged(session, seeded.user_id, "invoice_due") == [(invoice_id, "pending")] * 2

  async def test_settles_a_claim_to_sent_or_removes_it_for_a_retry(self, session: AsyncSession) -> None:
    seeded, sent, declined, log = await seed_company(session), uuid4(), uuid4(), RecordingLog()
    for order_id in (sent, declined):
      assert await _claim_notice(session, seeded.company_id, seeded.user_id, order_id) == "won"
    await _settle_claims(session, seeded.user_id, [sent], "sent", log)
    await _settle_claims(session, seeded.user_id, [declined], "release", log)
    assert await logged(session, seeded.user_id, "payment_failed") == [(sent, "sent")]
    # The retry after a refused send claims again.
    assert await _claim_notice(session, seeded.company_id, seeded.user_id, declined) == "won"
