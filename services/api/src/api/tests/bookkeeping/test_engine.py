"""The engine paths bookkeeping.api.01 ported early (createJournalEntry, reverseEntry and their RPCs), against the
real database and its integrity triggers. Cases follow lib/bookkeeping/__tests__/engine.test.ts where it pinned them
(validation errors, storno shape and guards); its other cases belong to bookkeeping.api.05's functions.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import engine
from api.bookkeeping.service import (
  AccountsNotInChartError,
  BookkeepingDatabaseError,
  CannotReverseNonPostedError,
  CannotReverseStornoError,
  CorrectionChainTooDeepError,
  EntryDateOutsideFiscalPeriodError,
  FiscalPeriodNotFoundError,
  JournalEntryNotBalancedError,
  JournalEntryNotFoundError,
  JournalLineBothSidesNonZeroError,
  JournalLineNegativeAmountError,
  get_unused_voucher_allocation,
)
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs, insert_accounts
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


async def seeded_with_accounts(session: AsyncSession) -> Seeded:
  s = await seed_company(session)
  await insert_accounts(session, s.company_id, s.user_id, "1510", "1930", "2440", "3001", "6110")
  return s


def entry_input(s: Seeded, lines: list[dict[str, Any]] | None = None, **overrides: Any) -> dict[str, Any]:
  return {
    "fiscal_period_id": str(s.fiscal_period_id),
    "entry_date": "2026-03-15",
    "description": "Kontorsmaterial",
    "source_type": "manual",
    "lines": lines
    if lines is not None
    else [
      {"account_number": "6110", "debit_amount": 100, "credit_amount": 0, "line_description": "Papper"},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 100},
    ],
    **overrides,
  }


class TestCreateJournalEntry:
  async def test_posts_a_balanced_entry_with_the_next_voucher_number(self, session: AsyncSession) -> None:
    s = await seeded_with_accounts(session)
    first = await engine.create_journal_entry(session, s.company_id, s.user_id, entry_input(s))
    second = await engine.create_journal_entry(session, s.company_id, s.user_id, entry_input(s, description="Andra"))
    assert (first["status"], first["voucher_number"], first["voucher_series"]) == ("posted", 1, "A")
    assert second["voucher_number"] == 2
    assert [(l["account_number"], l["debit_amount"], l["credit_amount"]) for l in first["lines"]] == [("6110", 100, 0), ("1930", 0, 100)]
    assert first["lines"][0]["line_description"] == "Papper"
    assert first["lines"][0]["account_id"] is not None

  async def test_uses_the_source_types_default_series_from_settings(self, session: AsyncSession) -> None:
    s = await seeded_with_accounts(session)
    await session.execute(
      text("INSERT INTO company_settings (company_id, user_id, default_voucher_series_per_source_type) VALUES (:c, :u, '{\"manual\": \"M\"}')"),
      {"c": s.company_id, "u": s.user_id},
    )
    entry = await engine.create_journal_entry(session, s.company_id, s.user_id, entry_input(s))
    assert entry["voucher_series"] == "M"
    explicit = await engine.create_journal_entry(session, s.company_id, s.user_id, entry_input(s, voucher_series="B"))
    assert explicit["voucher_series"] == "B"

  async def test_refuses_an_unbalanced_entry(self, session: AsyncSession) -> None:
    s = await seeded_with_accounts(session)
    lines = [{"account_number": "6110", "debit_amount": 100.004, "credit_amount": 0}, {"account_number": "1930", "debit_amount": 0, "credit_amount": 99}]
    with pytest.raises(JournalEntryNotBalancedError) as raised:
      await engine.create_journal_entry(session, s.company_id, s.user_id, entry_input(s, lines))
    assert (raised.value.totalDebit, raised.value.totalCredit, raised.value.kind) == (Decimal(100), Decimal(99), "draft")
    assert str(raised.value) == "Journal entry is not balanced: debits (100) != credits (99)"

  async def test_refuses_a_zero_entry(self, session: AsyncSession) -> None:
    s = await seeded_with_accounts(session)
    lines = [{"account_number": "6110", "debit_amount": 0, "credit_amount": 0}, {"account_number": "1930", "debit_amount": 0, "credit_amount": 0}]
    with pytest.raises(JournalEntryNotBalancedError):
      await engine.create_journal_entry(session, s.company_id, s.user_id, entry_input(s, lines))

  async def test_refuses_a_negative_line_and_a_two_sided_line(self, session: AsyncSession) -> None:
    s = await seeded_with_accounts(session)
    negative = [{"account_number": "6110", "debit_amount": -0.25, "credit_amount": 0}, {"account_number": "1930", "debit_amount": 0, "credit_amount": -0.25}]
    with pytest.raises(JournalLineNegativeAmountError) as raised:
      await engine.create_journal_entry(session, s.company_id, s.user_id, entry_input(s, negative))
    assert raised.value.accountNumber == "6110"
    both = [{"account_number": "6110", "debit_amount": 50, "credit_amount": 50}, {"account_number": "1930", "debit_amount": 0, "credit_amount": 0}]
    with pytest.raises(JournalLineBothSidesNonZeroError):
      await engine.create_journal_entry(session, s.company_id, s.user_id, entry_input(s, both))

  async def test_refuses_an_unknown_period_and_a_date_outside_it(self, session: AsyncSession) -> None:
    s = await seeded_with_accounts(session)
    other = await seed_company(session)
    with pytest.raises(FiscalPeriodNotFoundError):
      await engine.create_journal_entry(session, s.company_id, s.user_id, entry_input(s, fiscal_period_id=str(other.fiscal_period_id)))
    with pytest.raises(EntryDateOutsideFiscalPeriodError) as raised:
      await engine.create_journal_entry(session, s.company_id, s.user_id, entry_input(s, entry_date="2027-01-01"))
    assert str(raised.value) == 'Entry date 2027-01-01 is outside fiscal period "2026" (2026-01-01 - 2026-12-31)'

  async def test_refuses_accounts_missing_from_the_chart_sorted_numerically(self, session: AsyncSession) -> None:
    s = await seeded_with_accounts(session)
    lines = [
      {"account_number": "7010", "debit_amount": 50, "credit_amount": 0},
      {"account_number": "245", "debit_amount": 50, "credit_amount": 0},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 100},
    ]
    with pytest.raises(AccountsNotInChartError) as raised:
      await engine.create_journal_entry(session, s.company_id, s.user_id, entry_input(s, lines))
    assert raised.value.accountNumbers == ["245", "7010"]
    assert await scalar(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=s.company_id) == 0

  async def test_a_refused_commit_cancels_the_draft_and_keeps_the_transaction(self, session: AsyncSession) -> None:
    s = await seeded_with_accounts(session)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p"), {"p": s.fiscal_period_id})
    with pytest.raises(BookkeepingDatabaseError):
      await engine.create_journal_entry(session, s.company_id, s.user_id, entry_input(s))
    assert await scalar(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c AND status IN ('draft', 'posted')", c=s.company_id) == 0


class TestReverseEntry:
  async def test_posts_the_mirror_and_marks_the_original_reversed(self, session: AsyncSession) -> None:
    s = await seeded_with_accounts(session)
    original = await engine.create_journal_entry(
      session,
      s.company_id,
      s.user_id,
      entry_input(
        s,
        [
          {"account_number": "6110", "debit_amount": 80, "credit_amount": 0, "dimensions": {"1": "KS1"}},
          {"account_number": "2440", "debit_amount": 20, "credit_amount": 0},
          {"account_number": "1930", "debit_amount": 0, "credit_amount": 100, "line_description": "Bank"},
        ],
      ),
    )
    storno = await engine.reverse_entry(session, s.company_id, s.user_id, original["id"])
    assert (storno["status"], storno["source_type"], storno["voucher_number"]) == ("posted", "storno", 2)
    assert storno["reverses_id"] == original["id"]
    assert storno["description"] == "Makulering: Kontorsmaterial"
    assert storno["entry_date"] == original["entry_date"]
    assert [(l["account_number"], l["debit_amount"], l["credit_amount"], l["line_description"]) for l in storno["lines"]] == [
      ("6110", 0, 80, "Reversal: "),
      ("2440", 0, 20, "Reversal: "),
      ("1930", 100, 0, "Reversal: Bank"),
    ]
    assert storno["lines"][0]["dimensions"] == {"1": "KS1"}
    row = (await session.execute(text("SELECT status, reversed_by_id::text FROM journal_entries WHERE id = :id"), {"id": original["id"]})).one()
    assert tuple(row) == ("reversed", storno["id"])

  async def test_takes_an_explicit_reversal_date(self, session: AsyncSession) -> None:
    s = await seeded_with_accounts(session)
    original = await engine.create_journal_entry(session, s.company_id, s.user_id, entry_input(s))
    storno = await engine.reverse_entry(session, s.company_id, s.user_id, original["id"], "2026-04-01")
    assert storno["entry_date"] == "2026-04-01"

  async def test_reverses_through_an_account_deactivated_since(self, session: AsyncSession) -> None:
    s = await seeded_with_accounts(session)
    original = await engine.create_journal_entry(session, s.company_id, s.user_id, entry_input(s))
    await session.execute(text("UPDATE chart_of_accounts SET is_active = false WHERE company_id = :c AND account_number = '6110'"), {"c": s.company_id})
    storno = await engine.reverse_entry(session, s.company_id, s.user_id, original["id"])
    assert storno["status"] == "posted"

  async def test_refuses_an_unknown_entry_a_draft_a_storno_and_a_second_reversal(self, session: AsyncSession) -> None:
    s = await seeded_with_accounts(session)
    other = await seed_company(session)
    with pytest.raises(JournalEntryNotFoundError):
      await engine.reverse_entry(session, s.company_id, s.user_id, str(UUID(int=1)))
    with pytest.raises(JournalEntryNotFoundError):
      await engine.reverse_entry(session, s.company_id, s.user_id, "not-a-uuid")
    foreign = await insert_draft_journal_entry(session, other)
    with pytest.raises(JournalEntryNotFoundError):
      await engine.reverse_entry(session, s.company_id, s.user_id, str(foreign))
    draft = await insert_draft_journal_entry(session, s)
    with pytest.raises(CannotReverseNonPostedError) as raised:
      await engine.reverse_entry(session, s.company_id, s.user_id, str(draft))
    assert raised.value.currentStatus == "draft"
    original = await engine.create_journal_entry(session, s.company_id, s.user_id, entry_input(s))
    storno = await engine.reverse_entry(session, s.company_id, s.user_id, original["id"])
    with pytest.raises(CannotReverseStornoError):
      await engine.reverse_entry(session, s.company_id, s.user_id, storno["id"])
    with pytest.raises(CannotReverseNonPostedError) as again:
      await engine.reverse_entry(session, s.company_id, s.user_id, original["id"])
    assert again.value.currentStatus == "reversed"

  async def test_a_missing_account_refuses_before_any_voucher_number_is_drawn(self, session: AsyncSession) -> None:
    s = await seeded_with_accounts(session)
    original = await engine.create_journal_entry(session, s.company_id, s.user_id, entry_input(s))
    # The chart row gone behind the engine's back (only a deleted row still fails a storno).
    await session.execute(text("SET LOCAL session_replication_role = replica"))
    await session.execute(text("DELETE FROM chart_of_accounts WHERE company_id = :c AND account_number = '6110'"), {"c": s.company_id})
    await session.execute(text("SET LOCAL session_replication_role = origin"))
    with pytest.raises(AccountsNotInChartError) as raised:
      await engine.reverse_entry(session, s.company_id, s.user_id, original["id"])
    # At f55bc8614 the storno's number is drawn by its commit (bookkeeping.delta.20): a refusal before it burns none.
    assert get_unused_voucher_allocation(raised.value) is None
    assert await session.scalar(text("SELECT last_number FROM voucher_sequences WHERE company_id = :c"), {"c": s.company_id}) == 1

  async def test_the_chain_depth_guard_and_its_bypass(self, session: AsyncSession) -> None:
    s = await seeded_with_accounts(session)
    root = await engine.create_journal_entry(session, s.company_id, s.user_id, entry_input(s))
    parent = root
    # Three corrections deep: correction_of_id links walked backwards from the target.
    for _ in range(3):
      child = await engine.create_journal_entry(session, s.company_id, s.user_id, entry_input(s, source_type="correction"))
      await session.execute(text("SET LOCAL session_replication_role = replica"))
      await session.execute(text("UPDATE journal_entries SET correction_of_id = :p WHERE id = :id"), {"p": parent["id"], "id": child["id"]})
      await session.execute(text("SET LOCAL session_replication_role = origin"))
      parent = child
    with pytest.raises(CorrectionChainTooDeepError) as raised:
      await engine.reverse_entry(session, s.company_id, s.user_id, parent["id"])
    assert (raised.value.depth, raised.value.chainRootVoucher) == (3, "A1")
    storno = await engine.reverse_entry(session, s.company_id, s.user_id, parent["id"], allow_deep_chain=True)
    assert storno["status"] == "posted"

  async def test_reversing_a_payment_reverts_the_invoice_and_releases_the_bank_row(self, session: AsyncSession) -> None:
    s = await seeded_with_accounts(session)
    customer = await scalar(session, "INSERT INTO customers (user_id, company_id, name) VALUES (:u, :c, 'Kund AB') RETURNING id", u=s.user_id, c=s.company_id)
    invoice = await scalar(
      session,
      """INSERT INTO invoices (user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, subtotal, vat_amount, total,
                               paid_amount, remaining_amount, currency)
         VALUES (:u, :c, :cu, 'F1', '2026-03-01', '2099-03-31', 'paid', 100, 0, 100, 100, 0, 'SEK') RETURNING id""",
      u=s.user_id,
      c=s.company_id,
      cu=customer,
    )
    payment = await engine.create_journal_entry(
      session,
      s.company_id,
      s.user_id,
      entry_input(
        s,
        [{"account_number": "1930", "debit_amount": 100, "credit_amount": 0}, {"account_number": "1510", "debit_amount": 0, "credit_amount": 100}],
        source_type="invoice_paid",
        source_id=str(invoice),
      ),
    )
    await session.execute(
      text(
        "INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, journal_entry_id) VALUES (:u, :c, :i, '2026-03-15', 100, :je)"
      ),
      {"u": s.user_id, "c": s.company_id, "i": invoice, "je": payment["id"]},
    )
    await engine.reverse_entry(session, s.company_id, s.user_id, payment["id"])
    row = (await session.execute(text("SELECT status, paid_amount, remaining_amount, paid_at FROM invoices WHERE id = :i"), {"i": invoice})).one()
    assert (row[0], row[1], row[2], row[3]) == ("sent", 0, 100, None)
    assert await scalar(session, "SELECT count(*) FROM invoice_payments WHERE invoice_id = :i", i=invoice) == 0
