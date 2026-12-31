"""Port of tests/pg/stripe-integration.pg.test.ts (migrations 20260712100000_stripe_connections to
20260712100500_journal_source_type_stripe_payout): the stripe_payout source type, the connections' tenancy and single active
row, the event and payout ledgers' reads and idempotency keys, and invoices.payment_link_auto's default.

Accounted's RLS policies are, in Fortknox (PLAN 4.1 step 4, 4.2): the SELECT policies are the CompanyScoped hook
(company_scope), the connections' INSERT policy the kept aa_enforce_company_writer_role trigger.

Not ported: the refused member INSERT into stripe_payment_events and stripe_payouts. It was the authenticated database role
without an INSERT policy; Fortknox has no such role, and no code writes the two ledgers (their writer, the Stripe sync, is
deleted upstream at the pin)."""

from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.webshops import StripeConnection, StripePaymentEvent, StripePayout
from api.tests.fixtures.pg import Seeded, as_user, insert_balanced_lines, insert_draft_journal_entry, refused, scalar, seed_company
from api.tests.webshops.conftest import insert, row
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def set_source_type(session: AsyncSession, source_type: str) -> UUID:
  s = await seed_company(session)
  entry = await insert_draft_journal_entry(session, s)
  await insert_balanced_lines(session, entry)
  await session.execute(text("UPDATE journal_entries SET source_type = :t WHERE id = :id"), {"t": source_type, "id": entry})
  return entry


async def connect(session: AsyncSession, s: Seeded, status: str = "active", **columns: object) -> UUID:
  return await insert(session, "stripe_connections", company_id=s.company_id, user_id=s.user_id, status=status, **columns)


class TestStripePayoutSourceType:
  async def test_accepts_stripe_payout(self, session: AsyncSession) -> None:
    entry = await set_source_type(session, "stripe_payout")
    assert await scalar(session, "SELECT source_type FROM journal_entries WHERE id = :id", id=entry) == "stripe_payout"

  async def test_still_rejects_values_outside_the_check_list(self, session: AsyncSession) -> None:
    async with refused(session) as refusal:
      await set_source_type(session, "paypal_payout")
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "journal_entries_source_type_check")

  async def test_exactly_one_source_type_check_exists_under_the_canonical_name(self, session: AsyncSession) -> None:
    names = await session.execute(
      text("SELECT conname FROM pg_constraint WHERE conrelid = 'public.journal_entries'::regclass AND conname LIKE '%source_type%'")
    )
    assert list(names.scalars()) == ["journal_entries_source_type_check"]


class TestStripeConnections:
  async def test_a_member_can_insert_and_read_their_company_connection(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with as_user(session, s.user_id, s.company_id):
      connection = await connect(session, s, "pending", oauth_state=uuid4())
    async with company_scope(session, s.user_id, s.company_id):
      rows = (await session.execute(select(StripeConnection.id, StripeConnection.status))).all()
    assert [tuple(r) for r in rows] == [(connection, "pending")]

  async def test_a_non_member_sees_nothing_and_cannot_insert_for_a_foreign_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await connect(session, s)
    outsider = await seed_company(session)
    async with company_scope(session, outsider.user_id, s.company_id):
      assert (await session.execute(select(StripeConnection.id))).all() == []
    async with as_user(session, outsider.user_id, s.company_id):
      async with refused(session, "row-level security") as refusal:
        await insert(session, "stripe_connections", company_id=s.company_id, user_id=outsider.user_id, status="pending")
    assert refusal.sqlstate == "42501"

  async def test_only_one_active_connection_per_company_is_allowed(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await connect(session, s, stripe_account_id="acct_pg_one")
    async with refused(session) as refusal:
      await connect(session, s, stripe_account_id="acct_pg_two")
    assert (refusal.sqlstate, refusal.constraint) == ("23505", "stripe_connections_one_active_per_company")


class TestStripeLedgers:
  async def test_members_read_their_company_rows(self, session: AsyncSession) -> None:
    """The refused member INSERT half has no counterpart (module docstring); a stranger's read is added."""
    s, other = await seed_company(session), await seed_company(session)
    ids = {"company_id": s.company_id, "connection_id": await connect(session, s)}
    await insert(session, "stripe_payment_events", **ids, stripe_event_id="evt_pg_1", status="needs_review", reason="amount_mismatch")
    await insert(session, "stripe_payouts", **ids, payout_id="po_pg_1", status="booked")

    async with company_scope(session, s.user_id, s.company_id):
      assert list((await session.execute(select(StripePaymentEvent.reason))).scalars()) == ["amount_mismatch"]
      assert list((await session.execute(select(StripePayout.payout_id))).scalars()) == ["po_pg_1"]
    async with company_scope(session, other.user_id, other.company_id):
      assert (await session.execute(select(StripePaymentEvent.id))).all() == []
      assert (await session.execute(select(StripePayout.id))).all() == []

  async def test_duplicate_event_and_payout_claims_are_rejected(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    claim = {"company_id": s.company_id, "connection_id": await connect(session, s), "status": "processing"}
    for table, key in (("stripe_payment_events", {"stripe_event_id": "evt_dup"}), ("stripe_payouts", {"payout_id": "po_dup"})):
      await insert(session, table, **claim, **key)
      async with refused(session) as refusal:
        await insert(session, table, **claim, **key)
      assert refusal.sqlstate == "23505"


async def test_payment_link_auto_defaults_to_true(session: AsyncSession) -> None:
  s = await seed_company(session)
  customer = await insert(session, "customers", company_id=s.company_id, user_id=s.user_id, name="PG Test AB")
  invoice = await insert(
    session,
    "invoices",
    company_id=s.company_id,
    user_id=s.user_id,
    customer_id=customer,
    invoice_date=date(2026, 7, 1),
    due_date=date(2026, 7, 31),
    subtotal=Decimal(100),
    vat_amount=Decimal(25),
    total=Decimal(125),
    status="draft",
  )
  stored = await row(session, "invoices", invoice)
  assert (stored["payment_link_auto"], stored["stripe_payment_link_id"]) == (True, None)
