"""Database-backed cases for the early port of suggestions.ts (its own test file is a later chunk's): the amount
re-check confirmJournalEntrySuggestions runs before it links a suggested pair."""

from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest
from api.reconciliation import suggestions
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, insert_transaction
from api.tests.reconciliation.fakes import MatchLog, install_fakes
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture
def match_log(monkeypatch: pytest.MonkeyPatch) -> MatchLog:
  return install_fakes(monkeypatch)


async def suggested_pair(session: AsyncSession, s: Seeded, amount: str) -> tuple[UUID, UUID]:
  """A posted 1930 voucher of -400 and a transaction suggesting it, whose amount is `amount` (a numeric literal)."""
  je = await insert_posted_journal_entry(
    session, s, voucher_number=1, entry_date=date(2026, 6, 12), lines=(Line("1930", credit_amount=400), Line("5010", debit_amount=400))
  )
  tx = await insert_transaction(session, s.company_id, s.user_id, amount=-400, transaction_date=date(2026, 6, 14))
  await session.execute(
    text("""
      UPDATE transactions SET amount = CAST(:amount AS numeric), potential_journal_entry_id = :je,
             potential_match_method = 'auto_date_range', potential_match_confidence = 0.85
       WHERE id = :t
    """),
    {"amount": amount, "je": je, "t": tx},
  )
  return je, tx


class TestConfirmSuggestionAmountCheck:
  async def test_a_nan_amount_skips_the_pair_with_the_unreadable_amount_message(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # transactions.amount is numeric NOT NULL with no CHECK against 'NaN': Number(tx.amount) is NaN in Accounted, which
    # answered 'Transaktionens belopp kunde inte läsas' before the tolerance and sign checks (no 500, no link).
    _, tx = await suggested_pair(session, tenant, "NaN")
    result = await suggestions.confirm_journal_entry_suggestions(session, tenant.company_id, tenant.user_id, [str(tx)])
    assert result.confirmed == []
    assert [(s.transaction_id, s.reason, s.message) for s in result.skipped] == [(str(tx), "amount_mismatch", "Transaktionens belopp kunde inte läsas")]
    pointer = (await session.execute(text("SELECT journal_entry_id FROM transactions WHERE id = :t"), {"t": tx})).scalar()
    assert pointer is None

  async def test_the_unreadable_check_sees_the_raw_decimal(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    je, _ = await suggested_pair(session, tenant, "-400")
    tx = {"potential_journal_entry_id": str(je), "currency": "SEK", "amount": Decimal("NaN")}
    assert await suggestions._verify_suggested_amount(session, tenant.company_id, tx, "1930") == "Transaktionens belopp kunde inte läsas"
    assert await suggestions._verify_suggested_amount(session, tenant.company_id, {**tx, "amount": Decimal("-400")}, "1930") is None
    assert (
      await suggestions._verify_suggested_amount(session, tenant.company_id, {**tx, "amount": Decimal("400")}, "1930")
      == "Riktningen stämmer inte längre med verifikationen"
    )
