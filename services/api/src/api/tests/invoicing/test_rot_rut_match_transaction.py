"""Port of src/lib/invoices/__tests__/rot-rut-match-transaction.test.ts (7): match_transaction_to_rot_rut_payout over a
real bank row, with the seams the TS mocked (the settle writers, resolveSettlementAccount) recorded here and
the verifikat that book the row as database rows. The writers themselves have their own suites (rot-rut-settle, invoicing.api.02)."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.bookkeeping import settlement_account
from api.invoices import rot_rut_settle
from api.invoices.rot_rut_match_transaction import match_transaction_to_rot_rut_payout
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import insert_cash_account, insert_transaction, replica
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

REQUEST_A = "22222222-2222-4222-8222-222222222222"
REQUEST_B = "44444444-4444-4444-8444-444444444444"
LOG = structlog.get_logger("test")


class Seams:
  def __init__(self) -> None:
    self.settlement_account = "1930"
    self.settle_calls: list[Any] = []
    self.settle_set_calls: list[Any] = []
    self.settle_answer: dict[str, Any] = {
      "ok": True,
      "journalEntryId": "je-1",
      "amount": 3000,
      "fullyPaid": True,
      "request": {"id": REQUEST_A, "name": "ROT 2026-07", "status": "paid"},
    }
    self.settle_set_answer: dict[str, Any] = {
      "ok": True,
      "journalEntryId": "je-2",
      "amount": 5000,
      "requests": [{"id": REQUEST_A, "name": "ROT 2026-07", "status": "paid"}, {"id": REQUEST_B, "name": "RUT 2026-07", "status": "paid"}],
    }


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> Seams:
  s = Seams()

  async def settle(session: Any, user_id: Any, company_id: Any, params: Any) -> Any:
    s.settle_calls.append((user_id, company_id, params))
    return s.settle_answer

  async def settle_set(session: Any, user_id: Any, company_id: Any, params: Any) -> Any:
    s.settle_set_calls.append((user_id, company_id, params))
    return s.settle_set_answer

  async def resolve(session: Any, company_id: Any, cash_account_id: Any, log: Any, currency: Any = None) -> str:
    return s.settlement_account

  monkeypatch.setattr(rot_rut_settle, "settle_rot_rut_payout_request", settle)
  monkeypatch.setattr(rot_rut_settle, "settle_rot_rut_payout_request_set", settle_set)
  monkeypatch.setattr(settlement_account, "resolve_settlement_account", resolve)
  return s


async def tx(session: AsyncSession, company: UUID, user: User, **columns: Any) -> str:
  """makeTxRow: a 3 000 kr SEK income row of 2026-07-10 on a cash account, without a voucher."""
  existing = (await session.execute(text("SELECT id FROM cash_accounts WHERE company_id = :c"), {"c": company})).scalar()
  ca = existing or await insert_cash_account(session, company)
  async with replica(session):
    tx_id = await insert_transaction(session, company, user.id, amount=columns.pop("amount", 3000), tx_date=date(2026, 7, 10), cash_account_id=ca, **columns)
  return str(tx_id)


def match(session: AsyncSession, company: UUID, user: User, tx_id: str, request_ids: list[str]) -> Any:
  return match_transaction_to_rot_rut_payout(session, user.id, company, {"transactionId": tx_id, "requestIds": request_ids}, LOG)


class TestMatchTransactionToRotRutPayout:
  async def test_refuses_an_empty_request_list_before_touching_the_database(self, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    assert await match(session, company, user, str(uuid4()), []) == {"ok": False, "kind": "code", "code": "ROT_RUT_REQUEST_NOT_FOUND"}

  async def test_reports_an_unknown_transaction(self, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    outcome = await match(session, company, user, str(uuid4()), [REQUEST_A])
    assert (outcome["ok"], outcome["code"]) == (False, "TX_CATEGORIZE_TX_NOT_FOUND")

  async def test_refuses_an_expense_row_and_a_non_sek_row(self, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    expense = await match(session, company, user, await tx(session, company, user, amount=-3000), [REQUEST_A])
    assert (expense["ok"], expense["code"]) == (False, "ROT_RUT_MATCH_NOT_INCOME")
    foreign = await match(session, company, user, await tx(session, company, user, currency="EUR"), [REQUEST_A])
    assert (foreign["ok"], foreign["code"]) == (False, "ROT_RUT_MATCH_CURRENCY")
    assert seams.settle_calls == []

  async def test_refuses_a_row_that_is_already_booked_and_an_ignored_row(self, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    # A live pointer.
    live = await match(session, company, user, await tx(session, company, user, journal_entry_id=await posted_entry(session, company, user)), [REQUEST_A])
    assert (live["ok"], live["code"]) == (False, "ROT_RUT_MATCH_TX_ALREADY_LINKED")

    # A bank_line junction row (a samlingsverifikat leaves journal_entry_id NULL).
    tx_id = await tx(session, company, user)
    async with replica(session):
      await session.execute(
        text("""
          INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
          VALUES (:u, :c, :t, :je, 3000, 'bank_line')
        """),
        {"u": user.id, "c": company, "t": UUID(tx_id), "je": await posted_entry(session, company, user)},
      )
    junction = await match(session, company, user, tx_id, [REQUEST_A])
    assert (junction["ok"], junction["code"]) == (False, "ROT_RUT_MATCH_TX_ALREADY_LINKED")

    ignored = await match(session, company, user, await tx(session, company, user, is_ignored=True), [REQUEST_A])
    assert (ignored["ok"], ignored["code"]) == (False, "BANK_ROW_IGNORED")
    assert seams.settle_calls == []

  async def test_settles_one_begaran_through_the_single_writer_with_the_row_as_amount_date_and_account(
    self, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    stale = uuid4()
    tx_id = await tx(session, company, user, journal_entry_id=stale)
    seams.settlement_account = "1920"
    outcome = await match(session, company, user, tx_id, [REQUEST_A])
    assert outcome["ok"] is True
    assert (outcome["journalEntryId"], outcome["amount"], outcome["request"]["id"], [r["id"] for r in outcome["requests"]]) == (
      "je-1",
      3000,
      REQUEST_A,
      [REQUEST_A],
    )
    assert seams.settle_calls == [
      (
        user.id,
        company,
        {
          "requestId": REQUEST_A,
          "paymentDate": "2026-07-10",
          "amount": 3000,
          "bankAccount": "1920",
          "transactionId": tx_id,
          "previousJournalEntryId": str(stale),
        },
      )
    ]
    assert seams.settle_set_calls == []

  async def test_settles_a_bundle_through_the_set_writer_de_duplicating_ids(self, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    tx_id = await tx(session, company, user, amount=5000)
    outcome = await match(session, company, user, tx_id, [REQUEST_A, REQUEST_B, REQUEST_A])
    assert (outcome["ok"], outcome["journalEntryId"], outcome["amount"], outcome["fullyPaid"]) == (True, "je-2", 5000, True)
    assert "request" not in outcome
    assert seams.settle_set_calls == [
      (
        user.id,
        company,
        {
          "requestIds": [REQUEST_A, REQUEST_B],
          "paymentDate": "2026-07-10",
          "amount": 5000,
          "bankAccount": "1930",
          "transactionId": tx_id,
          "previousJournalEntryId": None,
        },
      )
    ]
    assert seams.settle_calls == []

  async def test_passes_a_writer_refusal_through_unchanged(self, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    seams.settle_answer = {"ok": False, "kind": "code", "code": "ROT_RUT_SETTLE_AMOUNT_EXCEEDS", "details": {"amount": 3000, "expected_amount": 2500}}
    outcome = await match(session, company, user, await tx(session, company, user), [REQUEST_A])
    assert outcome == seams.settle_answer
