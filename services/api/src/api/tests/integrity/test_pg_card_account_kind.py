"""Port of tests/pg/card-account-kind.pg.test.ts: company cards as cash accounts (migration
20261028090000_cash_accounts_card_kind).

- the shape CHECKs: a card books on 2480-2489 / 2890 / 2894 / 2896 / 2899 only (2893 refused), is never a payee or the
  primary and carries no IBAN or bank connection; a bank row never books on a 2xxx account;
- the NULL-row fallback counts banks only: a company with one 1940 bank account and a card books an unbound row on
  1940, in bank_anchor_settlement_account (sql_integrity), capture_bank_booking_context (python_service,
  api.transactions.bank_booking_state) and guard_bank_booking_context alike;
- a card purchase D 6540 / K 2890 passes guard_bank_booking_context, the wrong side is refused, and the card's payment
  D 2890 / K 1930 passes;
- get_ledger_usage_stats and get_ledger_deep_context leave the card ledger out of a counterparty's dominant account:
  python_service RPCs not ported yet (api.agent.ledger_context, agent.api.02), so those two cases are needs_stub.

Each posting runs `commit_checks()` where the TS's commit fired the deferred balance checks.
"""

from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from api.agent.ledger_context import get_ledger_deep_context, get_ledger_usage_stats
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  commit_checks,
  insert_cash_account,
  insert_posted_bank_journal_entry,
  insert_transaction,
  refused,
  scalar,
  seed_company,
)
from api.transactions.bank_booking_state import capture_bank_booking_context
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

UNSET = object()


async def insert_card(
  session: AsyncSession,
  company_id: UUID,
  *,
  ledger_account: str = "2890",
  currency: str = "SEK",
  invoice_payee: bool = False,
  is_primary: bool = False,
  iban: str | None = None,
  source: str = "manual",
  card_issuer: str | None | object = UNSET,
  card_last4: list[str] | None | object = UNSET,
) -> UUID:
  card_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO cash_accounts
        (id, company_id, ledger_account, currency, name, kind, card_issuer, card_last4,
         invoice_payee, is_primary, iban, source)
      VALUES (:id, :c, :ledger, :currency, 'Företagskort', 'card', :issuer, :last4, :payee, :primary, :iban, :source)
    """),
    {
      "id": card_id,
      "c": company_id,
      "ledger": ledger_account,
      "currency": currency,
      "issuer": "eurocard" if card_issuer is UNSET else card_issuer,
      "last4": ["3667"] if card_last4 is UNSET else card_last4,
      "payee": invoice_payee,
      "primary": is_primary,
      "iban": iban,
      "source": source,
    },
  )
  return card_id


async def bind_merchant(session: AsyncSession, transaction_id: UUID, merchant_name: str, entry_id: UUID) -> None:
  await session.execute(
    text("UPDATE transactions SET merchant_name = :m, journal_entry_id = :e WHERE id = :t"),
    {"t": transaction_id, "m": merchant_name, "e": entry_id},
  )


async def anchor(session: AsyncSession, company_id: UUID) -> str:
  return await scalar(session, "SELECT public.bank_anchor_settlement_account(:c, NULL, 'SEK')", c=company_id)


async def post_bank(session: AsyncSession, seeded: Seeded, transaction_id: UUID, lines: list[Line], voucher_number: int = 1) -> UUID:
  entry_id = await insert_posted_bank_journal_entry(session, seeded, transaction_id=transaction_id, voucher_number=voucher_number, lines=lines)
  await commit_checks(session)
  return entry_id


class TestCashAccountsCardShape:
  async def test_accepts_a_card_on_each_allowed_liability_ledger(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    for ledger in ["2480", "2489", "2890", "2894", "2896", "2899"]:
      assert await insert_card(session, s.company_id, ledger_account=ledger)

  @pytest.mark.parametrize("ledger", ["2893", "2891", "2440", "1930", "6540"])
  async def test_refuses_a_card_on(self, session: AsyncSession, ledger: str) -> None:
    s = await seed_company(session)
    async with refused(session) as refusal:
      await insert_card(session, s.company_id, ledger_account=ledger)
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "cash_accounts_card_shape")

  async def test_refuses_a_card_that_is_a_customer_payee(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    # The payee trigger (cash_accounts_payee_admin_only) or the shape CHECK: either way the row never exists.
    async with refused(session):
      await insert_card(session, s.company_id, invoice_payee=True)
    assert await scalar(session, "SELECT count(*) FROM cash_accounts WHERE company_id = :c", c=s.company_id) == 0

  async def test_refuses_a_card_that_is_the_primary_account(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session) as refusal:
      await insert_card(session, s.company_id, is_primary=True)
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "cash_accounts_card_shape")

  async def test_refuses_a_card_with_an_iban_or_from_a_bank_feed(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session) as with_iban:
      await insert_card(session, s.company_id, iban="SE4550000000058398257466")
    assert with_iban.constraint == "cash_accounts_card_shape"
    async with refused(session) as from_feed:
      await insert_card(session, s.company_id, ledger_account="2899", source="enable_banking")
    assert from_feed.constraint == "cash_accounts_card_shape"

  async def test_refuses_card_fields_and_2xxx_ledgers_on_a_bank_row(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session) as on_2890:
      await insert_cash_account(session, s.company_id, "2890")
    assert on_2890.constraint == "cash_accounts_card_shape"
    bank_id = await insert_cash_account(session, s.company_id, "1930")
    async with refused(session) as issuer:
      await session.execute(text("UPDATE cash_accounts SET card_issuer = 'amex' WHERE id = :id"), {"id": bank_id})
    assert issuer.constraint == "cash_accounts_card_shape"
    assert await scalar(session, "SELECT kind FROM cash_accounts WHERE id = :id", id=bank_id) == "bank"

  async def test_checks_the_last_four_digits_and_the_issuer_shape(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    for last4 in (["366"], ["3667", "abcd"], []):
      async with refused(session) as refusal:
        await insert_card(session, s.company_id, card_last4=last4)
      assert refusal.constraint == "cash_accounts_card_last4_shape", last4
    async with refused(session) as issuer:
      await insert_card(session, s.company_id, card_issuer="Eurocard Företag")
    assert issuer.constraint == "cash_accounts_card_issuer_shape"
    assert await insert_card(session, s.company_id, card_last4=["3667", "1234"], card_issuer=None)

  async def test_keeps_one_card_per_ledger(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_card(session, s.company_id, ledger_account="2890")
    async with refused(session) as refusal:
      await insert_card(session, s.company_id, ledger_account="2890")
    assert refusal.sqlstate == "23505"


class TestTheUnboundRowFallbackIgnoresCards:
  async def test_books_a_null_row_on_the_only_bank_account_not_1930_once_a_card_exists(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_cash_account(session, s.company_id, "1940")
    await insert_card(session, s.company_id, ledger_account="2890")
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=-200, cash_account_id=None)

    assert await anchor(session, s.company_id) == "1940"
    captured = await capture_bank_booking_context(session, s.company_id, [tx])
    assert captured[0]["settlement_account"] == "1940"

    # guard_bank_booking_context recomputes the same ledger at posting.
    entry_id = await post_bank(session, s, tx, [Line("6540", debit_amount=200), Line("1940", credit_amount=200)])
    assert entry_id

  async def test_still_falls_back_to_1930_with_two_bank_accounts_in_the_currency(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_cash_account(session, s.company_id, "1940")
    await insert_cash_account(session, s.company_id, "1941")
    await insert_card(session, s.company_id, ledger_account="2899")
    assert await anchor(session, s.company_id) == "1930"

  async def test_never_answers_a_card_ledger_for_a_null_row_even_when_the_card_is_the_only_account(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_card(session, s.company_id, ledger_account="2890")
    assert await anchor(session, s.company_id) == "1930"


class TestBookingACardRow:
  async def test_posts_a_purchase_d_6540_k_2890_and_refuses_it_on_the_wrong_side(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_cash_account(session, s.company_id, "1930", is_primary=True)
    card_id = await insert_card(session, s.company_id, ledger_account="2890")
    purchase = await insert_transaction(session, s.company_id, s.user_id, amount=-349, cash_account_id=card_id)

    async with refused(session, "BANK_BOOKING_SETTLEMENT_CHANGED"):
      await post_bank(session, s, purchase, [Line("2890", debit_amount=349), Line("6540", credit_amount=349)])

    entry_id = await post_bank(
      session,
      s,
      purchase,
      [Line("6540", debit_amount=Decimal("279.2")), Line("2641", debit_amount=Decimal("69.8")), Line("2890", credit_amount=349)],
    )
    assert entry_id

  async def test_refuses_a_card_purchase_booked_on_the_bank_instead_of_the_card(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_cash_account(session, s.company_id, "1930", is_primary=True)
    card_id = await insert_card(session, s.company_id, ledger_account="2890")
    purchase = await insert_transaction(session, s.company_id, s.user_id, amount=-95, cash_account_id=card_id)
    async with refused(session, "BANK_BOOKING_SETTLEMENT_CHANGED"):
      await post_bank(session, s, purchase, [Line("6570", debit_amount=95), Line("1930", credit_amount=95)])

  async def test_posts_the_card_payment_d_2890_k_1930_from_the_card_inflow(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_cash_account(session, s.company_id, "1930", is_primary=True)
    card_id = await insert_card(session, s.company_id, ledger_account="2890")
    payment = await insert_transaction(session, s.company_id, s.user_id, amount=12345, cash_account_id=card_id)
    assert await post_bank(session, s, payment, [Line("2890", debit_amount=12345), Line("1930", credit_amount=12345)])


class TestLedgerStatisticsLeaveTheCardLedgerOut:
  @pytest.mark.needs_stub("api.agent.ledger_context.get_ledger_usage_stats")
  async def test_reports_the_cost_account_not_2890_as_a_card_merchants_dominant_account(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_cash_account(session, s.company_id, "1930", is_primary=True)
    card_id = await insert_card(session, s.company_id, ledger_account="2890")
    purchase = await insert_transaction(session, s.company_id, s.user_id, amount=-500, transaction_date=date(2026, 6, 1), cash_account_id=card_id)
    entry_id = await post_bank(session, s, purchase, [Line("6540", debit_amount=500), Line("2890", credit_amount=500)])
    await bind_merchant(session, purchase, "Kortbutiken Molnet", entry_id)

    stats = await get_ledger_usage_stats(session, s.company_id, date(2026, 1, 1))
    pattern = next(p for p in stats["counterparty_patterns"] if p["counterparty"] == "Kortbutiken Molnet")
    assert pattern["dominant_account_number"] == "6540"

    deep = await get_ledger_deep_context(session, s.company_id, None)
    entity = next(e for e in deep["counterparty_entities"] if e["name"] == "Kortbutiken Molnet")
    assert entity["dominant_account_number"] == "6540"
    assert Decimal(str(entity["dominant_account_total"])) == 1

  @pytest.mark.needs_stub("api.agent.ledger_context.get_ledger_usage_stats")
  async def test_still_counts_2890_for_a_company_that_has_no_card_on_it(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_cash_account(session, s.company_id, "1930", is_primary=True)
    row = await insert_transaction(session, s.company_id, s.user_id, amount=-500, transaction_date=date(2026, 6, 1))
    entry_id = await post_bank(session, s, row, [Line("2890", debit_amount=500), Line("1930", credit_amount=500)])
    await bind_merchant(session, row, "Skuldbolaget Norr", entry_id)
    stats = await get_ledger_usage_stats(session, s.company_id, date(2026, 1, 1))
    pattern = next(p for p in stats["counterparty_patterns"] if p["counterparty"] == "Skuldbolaget Norr")
    assert pattern["dominant_account_number"] == "2890"
