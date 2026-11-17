"""Port of tests/pg/inline-rattelse-bank-origin.pg.test.ts: the inline line rättelse (correct_entry_lines_inline,
api.bookkeeping.journal_rpc through the engine) recognizes a verifikat's bank origin (bank_booking_context) before the
bank row is linked, so the bank side cannot be moved off the bank amount, while contra-side and description fixes stay
open and a manual verifikat without an origin is corrected as before.

The TS ran each case in one transaction on a superuser client and rolled it back; here the test's session is that
transaction. The commit is the commit_journal_entry RPC (api.bookkeeping.journal_rpc) and the rättelse names its actor
through p_user_id, both without a signed-in user, as on that client. A refused rättelse runs in the RPC's savepoint,
so the state after it is the state before (the TS's SAVEPOINT refused)."""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import engine, journal_rpc
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.fixtures.pg import Seeded, commit_checks, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


class Origin:
  def __init__(self, owner: Seeded, entry_id: UUID, transaction_id: UUID, cash_id: UUID, bank_line_id: str, expense_line_id: str) -> None:
    self.owner = owner
    self.entry_id = entry_id
    self.transaction_id = transaction_id
    self.cash_id = cash_id
    self.bank_line_id = bank_line_id
    self.expense_line_id = expense_line_id


@pytest_asyncio.fixture
async def o(session: AsyncSession) -> Origin:
  owner = await seed_company(session)
  entry_id, transaction_id, cash_id = uuid4(), uuid4(), uuid4()
  await session.execute(
    text("INSERT INTO cash_accounts (id, company_id, ledger_account, currency, is_primary) VALUES (:id, :c, '1930', 'SEK', true)"),
    {"id": cash_id, "c": owner.company_id},
  )
  await session.execute(
    text("""
      INSERT INTO transactions (id, company_id, user_id, date, amount, currency, description, cash_account_id)
      VALUES (:id, :c, :u, '2026-06-01', -1000, 'SEK', 'PG inline bank origin', :cash)
    """),
    {"id": transaction_id, "c": owner.company_id, "u": owner.user_id, "cash": cash_id},
  )
  context = [
    {
      "transaction_id": str(transaction_id),
      "cash_account_id": str(cash_id),
      "settlement_account": "1930",
      "date": "2026-06-01",
      "amount": -1000,
      "currency": "SEK",
    }
  ]
  await session.execute(
    text("""
      INSERT INTO journal_entries
        (id, company_id, user_id, fiscal_period_id, entry_date, description, status, source_type, source_id, bank_booking_context, voucher_number)
      VALUES (:id, :c, :u, :fp, '2026-06-01', 'PG inline origin', 'draft', 'bank_transaction', :t, CAST(:ctx AS jsonb), 0)
    """),
    {"id": entry_id, "c": owner.company_id, "u": owner.user_id, "fp": owner.fiscal_period_id, "t": transaction_id, "ctx": json.dumps(context)},
  )
  lines = (
    await session.execute(
      text("""
        INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount)
        VALUES (:e, '1930', 0, 500), (:e, '5010', 500, 0) RETURNING id::text, account_number
      """),
      {"e": entry_id},
    )
  ).all()
  by_account = {account: line_id for line_id, account in lines}
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (company_id, user_id, account_number, account_name, account_class, account_type, normal_balance)
      SELECT :c, :u, number, 'Test ' || number, substr(number, 1, 1)::int, 'expense', 'debit'
        FROM unnest(ARRAY['1930', '1932', '5010', '5420']) number
    """),
    {"c": owner.company_id, "u": owner.user_id},
  )
  return Origin(owner, entry_id, transaction_id, cash_id, by_account["1930"], by_account["5010"])


async def post(session: AsyncSession, o: Origin, source_type: str = "bank_transaction") -> None:
  await session.execute(text("UPDATE journal_entries SET source_type = :t WHERE id = :id"), {"id": o.entry_id, "t": source_type})
  await journal_rpc.commit_journal_entry(session, o.owner.company_id, o.entry_id)
  await commit_checks(session)


async def correct(session: AsyncSession, o: Origin, ids: list[str], lines: list[dict[str, Any]]) -> dict[str, Any]:
  return await engine.correct_entry_lines_inline(session, o.owner.company_id, str(o.entry_id), ids, lines, o.owner.user_id)


async def preserved(session: AsyncSession, o: Origin) -> Any:
  return (
    await session.execute(
      text("""
        SELECT jsonb_build_object(
          'entry', (SELECT to_jsonb(j) FROM journal_entries j WHERE id = :id),
          'lines', (SELECT jsonb_agg(to_jsonb(l) ORDER BY id) FROM journal_entry_lines l WHERE journal_entry_id = :id),
          'logs', (SELECT jsonb_agg(to_jsonb(l) ORDER BY id) FROM journal_entry_rattelse_log l WHERE journal_entry_id = :id))
      """),
      {"id": o.entry_id},
    )
  ).scalar_one()


async def link(session: AsyncSession, o: Origin, transaction_id: UUID, amount: int) -> None:
  await session.execute(
    text("""
      INSERT INTO transaction_voucher_links (company_id, transaction_id, journal_entry_id, role, allocated_amount, user_id)
      VALUES (:c, :t, :e, 'bank_line', :a, :u)
    """),
    {"c": o.owner.company_id, "t": transaction_id, "e": o.entry_id, "a": amount, "u": o.owner.user_id},
  )


class TestInlineCorrectionRecognizesBankOriginsBeforeLinking:
  @pytest.mark.parametrize(
    "source_type", ["bank_transaction", "invoice_paid", "supplier_invoice_paid", "invoice_cash_payment", "supplier_invoice_cash_payment", "inbox_item"]
  )
  async def test_refuses_changing_the_bank_ledger_for_an_unlinked_origin(self, session: AsyncSession, o: Origin, source_type: str) -> None:
    await post(session, o, source_type)
    before = await preserved(session, o)
    with pytest.raises(journal_rpc.RpcError, match="kopplad till en banktransaktion"):
      await correct(session, o, [o.bank_line_id], [{"account_number": "1932", "credit_amount": 500}])
    assert await preserved(session, o) == before

  async def test_does_not_mistake_a_partial_payment_origin_for_authority_to_increase_the_voucher_to_the_full_source_amount(
    self, session: AsyncSession, o: Origin
  ) -> None:
    await post(session, o, "invoice_paid")
    with pytest.raises(journal_rpc.RpcError, match="kopplad till en banktransaktion"):
      await correct(
        session,
        o,
        [o.bank_line_id, o.expense_line_id],
        [{"account_number": "1930", "credit_amount": 1000}, {"account_number": "5010", "debit_amount": 1000}],
      )

  async def test_allows_a_bank_description_correction_with_identical_net_and_records_its_actor(self, session: AsyncSession, o: Origin) -> None:
    await post(session, o)
    result = await correct(session, o, [o.bank_line_id], [{"account_number": "1930", "credit_amount": 500, "line_description": "Corrected description"}])
    assert result["struck_count"] == 1
    assert result["added_count"] == 1
    after = await preserved(session, o)
    assert after["logs"][0]["actor"] == str(o.owner.user_id)
    assert after["entry"]["bank_booking_context"][0]["transaction_id"] == str(o.transaction_id)

  async def test_allows_expense_reclassification_while_preserving_the_bank_line_and_voucher_identity(self, session: AsyncSession, o: Origin) -> None:
    await post(session, o)
    before = await preserved(session, o)
    await correct(session, o, [o.expense_line_id], [{"account_number": "5420", "debit_amount": 500}])
    after = await preserved(session, o)

    def bank_line(state: Any) -> Any:
      return next(line for line in state["lines"] if line["id"] == o.bank_line_id)

    assert bank_line(after) == bank_line(before)
    assert after["entry"]["id"] == before["entry"]["id"]
    assert after["entry"]["voucher_number"] == before["entry"]["voucher_number"]
    assert after["entry"]["bank_booking_context"] == before["entry"]["bank_booking_context"]

  async def test_keeps_ordinary_manual_corrections_available_when_no_bank_origin_exists(self, session: AsyncSession, o: Origin) -> None:
    await session.execute(text("UPDATE journal_entries SET bank_booking_context = '[]', source_id = NULL WHERE id = :id"), {"id": o.entry_id})
    await post(session, o, "manual")
    result = await correct(session, o, [o.bank_line_id], [{"account_number": "1932", "credit_amount": 500}])
    assert result["struck_count"] == 1

  async def test_uses_the_existing_allocated_bank_amount_after_a_partial_voucher_is_linked(self, session: AsyncSession, o: Origin) -> None:
    await post(session, o, "invoice_paid")
    await link(session, o, o.transaction_id, -500)
    with pytest.raises(journal_rpc.RpcError, match="kopplad till en banktransaktion på -500"):
      await correct(
        session,
        o,
        [o.bank_line_id, o.expense_line_id],
        [{"account_number": "1930", "credit_amount": 1000}, {"account_number": "5010", "debit_amount": 1000}],
      )

  async def test_does_not_treat_one_completed_link_as_completion_of_a_multi_origin_voucher(self, session: AsyncSession, o: Origin) -> None:
    other = uuid4()
    await session.execute(
      text("""
        INSERT INTO transactions (id, company_id, user_id, date, amount, currency, description, cash_account_id)
        VALUES (:id, :c, :u, '2026-06-01', -500, 'SEK', 'PG second inline origin', :cash)
      """),
      {"id": other, "c": o.owner.company_id, "u": o.owner.user_id, "cash": o.cash_id},
    )
    await session.execute(
      text("""
        UPDATE journal_entries SET bank_booking_context = bank_booking_context || jsonb_build_array(
          jsonb_build_object('transaction_id', CAST(:t AS uuid), 'cash_account_id', CAST(:cash AS uuid), 'settlement_account', '1930',
                             'date', '2026-06-01', 'amount', -500, 'currency', 'SEK'))
         WHERE id = :id
      """),
      {"id": o.entry_id, "t": str(other), "cash": str(o.cash_id)},
    )
    await post(session, o)
    await link(session, o, o.transaction_id, -250)
    with pytest.raises(journal_rpc.RpcError, match="kopplad till en banktransaktion eller betalning"):
      await correct(
        session,
        o,
        [o.bank_line_id, o.expense_line_id],
        [{"account_number": "1930", "credit_amount": 250}, {"account_number": "5010", "debit_amount": 250}],
      )
