"""Port of src/lib/reports/__tests__/kassaflodesanalys-tax.test.ts, over real verifikat where the TS answered from memory."""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from api.common.error_messages import get_error_message
from api.reports import cash_flow_evidence, cash_flow_tax
from api.reports.cash_flow_tax import CashFlowTaxAllocationError
from api.tests.reports.cash_flow_books import Line, assert_balanced, cash_flow, open_with, pair, post_all, report
from api.tests.reports.conftest import Books
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

MESSAGES = Path(__file__).parents[6] / "apps/web/src/messages"

type Pair = tuple[Any, ...]
"""(debit account, credit account[, amount[, source_type]]): 1 000 kr and manual unless said."""

# name: (opening, verifikat, income tax paid, change in cash). A deposit alone does not say which tax it will settle: tax None.
YEARS: dict[str, tuple[Pair | None, list[Pair], Any, Any]] = {
  "unpaid income tax on 2510": (None, [("8910", "2510")], 0, 0),
  "unpaid income tax on 2512": (None, [("8910", "2512")], 0, 0),
  "unpaid foreign income tax on 6997 and 2517": (None, [("6997", "2517")], 0, 0),
  "foreign income tax paid directly on 6996": (None, [("6996", "1930")], -1000, -1000),
  "foreign tax accrual and partial settlement": (None, [("6997", "2517"), ("2517", "1930", 400)], -400, -400),
  "foreign tax expense reclassified when paid": (None, [("6997", "2517"), ("2517", "1930"), ("6996", "6997")], -1000, -1000),
  "foreign income tax refund on an operating expense account": (None, [("1930", "6996")], 1000, 1000),
  "imported unpaid income tax on 2510": (None, [("8910", "2510", 1000, "import")], 0, 0),
  "our own year-end provision is an unpaid tax": (None, [("8910", "2512", 1000, "year_end")], 0, 0),
  "2510 accrual and full payment": (None, [("8910", "2510"), ("2510", "1930")], -1000, -1000),
  "2512 accrual and full payment": (None, [("8910", "2512"), ("2512", "1930")], -1000, -1000),
  "2510 accrual and partial payment": (None, [("8910", "2510"), ("2510", "1930", 400)], -400, -400),
  "payment of the opening 2510 debt": (("1930", "2510"), [("2510", "1930")], -1000, -1000),
  "payment of the opening 2512 debt": (("1930", "2512"), [("2512", "1930")], -1000, -1000),
  "prepaid income tax on 2518": (None, [("2518", "1930", 400)], -400, -400),
  "income tax refund from 1640": (("1640", "2091", 400), [("1930", "1640", 400)], 400, 400),
  "reversal of an unpaid tax": (("1930", "2510"), [("2510", "8910")], 0, 0),
  "tax debt moved from 2512 to 2510": (("1930", "2512"), [("2512", "2510")], 0, 0),
  "deferred tax without payment": (None, [("8940", "2240")], 0, 0),
  "no activity": (None, [], 0, 0),
  "interest income and an unpaid tax": (None, [("1930", "8310", 100), ("8910", "2510")], 0, 100),
  "partial payment with ore": (None, [("8910", "2510", "1000.01"), ("2510", "1930", "400.02")], Decimal("-400.02"), Decimal("-400.02")),
  "bank deposit to skattekontot only": (None, [("1630", "1930")], None, -1000),
  "income tax charged to the skattekonto balance": (("1630", "2510"), [("2510", "1630")], None, 0),
  "income tax funded and settled through skattekontot": (None, [("8910", "2512"), ("1630", "1930"), ("2512", "1630")], -1000, -1000),
  "prepaid F-skatt through skattekontot": (None, [("1630", "1930"), ("2518", "1630")], -1000, -1000),
  "our own provision paid through skattekontot": (None, [("8910", "2512", 1000, "year_end"), ("1630", "1930"), ("2512", "1630")], -1000, -1000),
  "löneskatt accrued on 2514": (None, [("7533", "2514")], 0, 0),
  "löneskatt paid through 2514": (None, [("7533", "2514"), ("2514", "1930")], 0, -1000),
  "löneskatt moved to the generic 2510": (("1930", "2514"), [("2514", "2510")], 0, 0),
  "moms settled against the skattekonto balance": (("1630", "2650"), [("2650", "1630")], 0, 0),
}


@pytest.mark.parametrize("name", YEARS)
async def test_the_income_tax_paid(books: Books, name: str) -> None:
  opening, verifikat, tax, cash = YEARS[name]
  await open_with(books, *(pair(*opening) if opening else ()))
  for debit, credit, *rest in verifikat:
    amount, source = [*rest, *(1000, "manual")[len(rest) :]]
    await books.verifikat("2026-12-31", *pair(debit, credit, amount), source_type=source)
  found = await report(books)
  await assert_balanced(books)
  if tax is not None:
    assert found["lopande"]["skatt_betald"] == tax
  assert found["reconciliation"]["delta_actual"] == found["total_cash_flow"] == cash
  assert found["reconciliation"]["is_reconciled"] is True


def tax_and_cash(found: dict[str, Any]) -> tuple[Any, Any]:
  return found["lopande"]["skatt_betald"], found["total_cash_flow"]


class TestEvidence:
  @pytest.mark.parametrize(("expense", "debt"), [("7533", "2510"), ("5191", "2513"), ("7533", "2514"), ("7550", "2515")])
  async def test_another_unpaid_tax_is_working_capital(self, books: Books, expense: str, debt: str) -> None:
    found = await cash_flow(books, pair(expense, debt))
    assert tax_and_cash(found) == (0, 0)
    assert found["lopande"]["delta_kortfristiga_skulder"] == 1000

  async def test_a_move_from_generic_tax_to_loneskatt_is_no_cash(self, books: Books) -> None:
    assert tax_and_cash(await cash_flow(books, pair("2510", "2514"))) == (0, 0)

  async def test_a_combined_payment_of_two_debts_kept_apart(self, books: Books) -> None:
    found = await cash_flow(books, (("2510", 1000, 0), ("2514", 500, 0), ("1930", 0, 1500)))
    assert tax_and_cash(found) == (-1000, -1500)
    assert found["lopande"]["delta_kortfristiga_skulder"] == -500

  async def test_a_refund_is_positive_and_a_deferred_tax_beside_it_stays_out(self, books: Books) -> None:
    found = await cash_flow(books, pair("1930", "8930", "123.45"), pair("8940", "2240"))
    assert tax_and_cash(found) == (Decimal("123.45"), Decimal("123.45"))

  @pytest.mark.parametrize("provision", [pair("8910", "2510"), pair("7533", "2514")], ids=["income tax", "löneskatt"])
  async def test_an_ordinary_provision_reads_no_journal(self, books: Books, monkeypatch: pytest.MonkeyPatch, provision: tuple[Line, Line]) -> None:
    reads = [AsyncMock(wraps=module.fetch_entry_lines) for module in (cash_flow_tax, cash_flow_evidence)]
    for module, read in zip((cash_flow_tax, cash_flow_evidence), reads, strict=True):
      monkeypatch.setattr(module, "fetch_entry_lines", read)
    await cash_flow(books, provision)
    for read in reads:
      read.assert_not_awaited()

  async def test_a_reversed_move_nets_with_its_storno(self, books: Books) -> None:
    original = await books.verifikat("2026-03-01", *pair("2514", "2510"), status="reversed")
    await books.verifikat("2026-03-02", *pair("2510", "2514"), source_type="storno", reverses_id=original)
    assert tax_and_cash(await report(books)) == (0, 0)

  async def test_reversals_and_corrections_of_the_year_before_net_too(self, books: Books) -> None:
    last_year = await books.insert("fiscal_periods", name="2025", period_start="2025-01-01", period_end="2025-12-31")
    original = await books.verifikat("2025-12-31", *pair("2514", "2510", 9000), source_type="year_end", status="reversed", fiscal_period_id=last_year)
    await books.verifikat("2026-01-10", *pair("2510", "2514", 9000), source_type="storno", reverses_id=original)
    await books.verifikat("2026-01-10", *pair("2514", "2510", 8000), source_type="correction", correction_of_id=original)
    await books.verifikat("2026-03-01", *pair("2514", "2510"))
    assert tax_and_cash(await report(books)) == (0, 0)

  async def test_a_draft_is_no_evidence(self, books: Books) -> None:
    await books.verifikat("2026-03-01", *pair("2514", "2510", 9000), status="draft")
    assert tax_and_cash(await cash_flow(books, pair("2514", "2510"))) == (0, 0)

  async def test_the_opening_balance_entry_is_no_evidence(self, books: Books) -> None:
    # Read as a movement it would be a settlement of both debts, and the move beside it refused.
    opening = await books.verifikat("2026-01-01", ("1930", 1000, 0), ("2514", 0, 400), ("2510", 0, 600))
    await books.session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = :e WHERE id = :p"), {"e": opening, "p": books.period_id})
    found = await cash_flow(books, pair("2514", "2510"))
    assert tax_and_cash(found) == (0, 0)
    assert found["reconciliation"]["delta_actual"] == 0

  async def test_reads_the_evidence_past_a_thousand_verifikat(self, books: Books) -> None:
    move: tuple[Line, Line] = pair("2514", "2510", 1)
    await post_all(books, [(str(books.period_id), "2026-06-15", move)] * 1001)
    found = await report(books)
    assert tax_and_cash(found) == (0, 0)
    assert found["lopande"]["delta_kortfristiga_skulder"] == 0

  async def test_a_failed_evidence_read_fails_the_report(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing_read(session: AsyncSession, **_: Any) -> None:
      await session.execute(text("SELECT no_such_column FROM journal_entries"))

    monkeypatch.setattr(cash_flow_tax, "fetch_entry_lines", failing_read)
    with pytest.raises(Exception, match="no_such_column"):
      await cash_flow(books, pair("2514", "2510"))


class TestRefusals:
  @pytest.mark.parametrize(
    "entries",
    [
      [pair("2514", "2510"), pair("2510", "1630", 400)],
      [(("2514", 1000, 0), ("2510", 0, 600), ("1930", 0, 400))],
      [pair("8980", "2510")],
    ],
    ids=["a move mixed with a settlement", "one verifikat whose pairing is unknown", "8980 is not assumed to be income tax"],
  )
  async def test_an_allocation_it_would_have_to_guess(self, books: Books, entries: list[tuple[Line, ...]]) -> None:
    with pytest.raises(CashFlowTaxAllocationError):
      await cash_flow(books, *entries)

  @pytest.mark.parametrize("day", ["2026-06-15", "2026-12-31"])
  async def test_a_result_transfer_through_8990_is_no_tax(self, books: Books, day: str) -> None:
    await books.verifikat(day, *pair("8990", "2099"), source_type="import")
    assert (await report(books))["lopande"]["skatt_betald"] == 0

  @pytest.mark.parametrize("locale", ["sv", "en"])
  async def test_the_refusal_is_told_in_the_users_language(self, locale: Any) -> None:
    messages = json.loads((MESSAGES / f"{locale}.json").read_text(encoding="utf-8"))
    assert get_error_message(CashFlowTaxAllocationError(), locale=locale) == messages["reports"]["cash_flow_tax_allocation_required"]
