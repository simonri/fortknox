"""lib/bookkeeping/__tests__/transaction-entries.test.ts: createTransactionJournalEntry (with the pre-FY clamp and the
cash account's verifikationsserie), buildTransactionEntryLines and buildDomesticExpenseLines.

Accounted mocked the engine's findFiscalPeriod and createJournalEntry (`captured` here) and answered the
earliest-fiscal-period and cash-account reads from a queued Supabase mock; here those reads run against real Postgres
rows. Ledger's currency helpers are faked with their TS bodies while they are PortStubs.

The moms taken back on a refund (crm#1136) and the refusal of a foreign row without a SEK value are
transaction-entries.ts at f55bc8614 (bookkeeping.delta.22), the latter raising an error class errors.ts adds
(bookkeeping.delta.20): strict xfails until those chunks land. buildDomesticExpenseLines is gone there; its cases stay
until the function goes.
"""

from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.service import InvalidMappingResultError, TransactionMissingSekValueError
from api.bookkeeping.transaction_entries import build_domestic_expense_lines, build_transaction_entry_lines, create_transaction_journal_entry
from api.money import js_math_round, to_double
from api.tests.bookkeeping.conftest import insert_period
from api.tests.bookkeeping.invoice_fakes import Captured
from api.tests.fixtures.accounted_rows import make_transaction
from api.tests.fixtures.pg import insert_cash_account
from api.tests.port_manifest import behind_pin, pending_repin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TRANSACTION_ENTRIES = "src/lib/bookkeeping/transaction-entries.ts"
ERRORS = "src/lib/bookkeeping/errors.ts"
ENTRIES_HEAD = behind_pin("files", TRANSACTION_ENTRIES, "the utgående moms taken back on a refund sits beside the debited revenue line")
MISSING_SEK_HEAD = pytest.mark.xfail(
  condition=bool({TRANSACTION_ENTRIES, ERRORS} & pending_repin("files")),
  reason=f"behind the pin until {TRANSACTION_ENTRIES} and {ERRORS} close: a foreign row without a SEK value is refused",
  strict=True,
)


@pytest.fixture(autouse=True)
def _owners(captured: Captured) -> None:
  """Every case runs with the engine mocked and the owner stubs faked (the captured fixture does both)."""


def make_mapping_result(**overrides: Any) -> dict[str, Any]:
  return {
    "rule": None,
    "debit_account": "5410",
    "credit_account": "1930",
    "risk_level": "LOW",
    "confidence": 0.95,
    "requires_review": False,
    "default_private": False,
    "vat_lines": [],
    "description": "Test mapping",
    **overrides,
  }


def vat_line(account: str, debit: float, credit: float, description: str, **extra: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, "description": description, **extra}


def line(lines: list[dict[str, Any]], account: str) -> dict[str, Any]:
  return next(row for row in lines if row["account_number"] == account)


def maybe_line(lines: list[dict[str, Any]], account: str) -> dict[str, Any] | None:
  return next((row for row in lines if row["account_number"] == account), None)


def amt(lines: list[dict[str, Any]], account: str, side: str) -> float:
  return to_double(line(lines, account)[side])


def assert_balanced(lines: list[dict[str, Any]]) -> None:
  total_debit = total_credit = 0.0
  for row in lines:
    total_debit += to_double(row["debit_amount"])
    total_credit += to_double(row["credit_amount"])
  assert abs(total_debit - total_credit) < 0.005
  assert total_debit > 0


async def book(transaction: dict[str, Any], mapping: dict[str, Any], notes: str | None = None, session: Any = None, company_id: Any = "company-1") -> Any:
  return await create_transaction_journal_entry(session, company_id, "user-1", transaction, mapping, notes)


# createTransactionJournalEntry


@pytest.mark.parametrize("amount", [-50, 50])
async def test_preserves_the_source_snapshot_and_chosen_settlement_side(captured: Captured, session: AsyncSession, company: UUID, amount: int) -> None:
  tx = make_transaction(id="source-1", cash_account_id="original-cash", amount=amount)
  mapping = make_mapping_result(credit_account="1940") if amount < 0 else make_mapping_result(debit_account="1940", credit_account="3001")
  await book(tx, mapping, session=session, company_id=company)
  assert captured.input["bank_booking_context"] == [
    {
      "transaction_id": tx["id"],
      "cash_account_id": "original-cash",
      "settlement_account": "1940",
      "date": tx["date"],
      "amount": amount,
      "currency": tx["currency"],
    }
  ]


async def test_normalizes_a_legacy_null_source_currency_to_sek(captured: Captured) -> None:
  await book(make_transaction(currency=None), make_mapping_result())
  assert captured.input["bank_booking_context"][0]["currency"] == "SEK"


async def test_throws_when_debit_account_is_missing(captured: Captured) -> None:
  with pytest.raises(InvalidMappingResultError, match="Invalid mapping result"):
    await book(make_transaction(), make_mapping_result(debit_account=""))


async def test_throws_when_credit_account_is_missing(captured: Captured) -> None:
  with pytest.raises(InvalidMappingResultError, match="Invalid mapping result"):
    await book(make_transaction(), make_mapping_result(credit_account=""))


async def test_returns_null_when_no_fiscal_period_and_the_company_has_no_periods(captured: Captured, session: AsyncSession, company: UUID) -> None:
  captured.period = None
  assert await book(make_transaction(), make_mapping_result(), session=session, company_id=company) is None
  assert captured.inputs == []


async def test_creates_private_expense_entry_for_ef(captured: Captured) -> None:
  await book(make_transaction(amount=-500, description="Lunch privat"), make_mapping_result(debit_account="2013", credit_account="1930", default_private=True))
  assert len(captured.inputs) == 1
  lines = captured.input["lines"]
  assert len(lines) == 2
  assert amt(lines, "2013", "debit_amount") == 500
  assert amt(lines, "2013", "credit_amount") == 0
  assert line(lines, "2013")["line_description"].startswith("Privat:")
  assert amt(lines, "1930", "credit_amount") == 500
  assert amt(lines, "1930", "debit_amount") == 0
  assert_balanced(lines)


async def test_creates_private_expense_entry_for_ab(captured: Captured) -> None:
  await book(make_transaction(amount=-1200, description="Privat uttag"), make_mapping_result(debit_account="2893", credit_account="1930", default_private=True))
  lines = captured.input["lines"]
  assert len(lines) == 2
  assert amt(lines, "2893", "debit_amount") == 1200
  assert amt(lines, "1930", "credit_amount") == 1200
  assert_balanced(lines)


async def test_creates_business_expense_without_vat(captured: Captured) -> None:
  await book(make_transaction(amount=-299, description="Office supplies"), make_mapping_result(debit_account="5410", credit_account="1930", vat_lines=[]))
  lines = captured.input["lines"]
  assert len(lines) == 2
  assert amt(lines, "5410", "debit_amount") == 299
  assert amt(lines, "1930", "credit_amount") == 299
  assert_balanced(lines)


async def test_creates_business_expense_with_25_percent_input_vat(captured: Captured) -> None:
  mapping = make_mapping_result(debit_account="5410", credit_account="1930", vat_lines=[vat_line("2641", 250, 0, "Ingående moms 25%")])
  await book(make_transaction(amount=-1250, description="Software license"), mapping)
  lines = captured.input["lines"]
  assert len(lines) == 3
  assert amt(lines, "2641", "debit_amount") == 250
  assert amt(lines, "5410", "debit_amount") == 1000
  assert amt(lines, "1930", "credit_amount") == 1250
  assert_balanced(lines)


async def test_nets_the_expense_line_against_an_underlag_vat_override(captured: Captured) -> None:
  mapping = make_mapping_result(debit_account="6071", credit_account="1930", vat_lines=[vat_line("2641", 42.43, 0, "Ingående moms (enligt underlag)")])
  await book(make_transaction(amount=-415.80, description="LEONH Repr"), mapping)
  lines = captured.input["lines"]
  assert len(lines) == 3
  assert amt(lines, "2641", "debit_amount") == 42.43
  assert amt(lines, "6071", "debit_amount") == 373.37
  assert amt(lines, "1930", "credit_amount") == 415.80
  assert_balanced(lines)


async def test_handles_vat_rounding_precision_on_expense(captured: Captured) -> None:
  mapping = make_mapping_result(debit_account="5410", credit_account="1930", vat_lines=[vat_line("2641", 199.50, 0, "Ingående moms 25%")])
  await book(make_transaction(amount=-997.50, description="Expense with rounding"), mapping)
  lines = captured.input["lines"]
  assert amt(lines, "5410", "debit_amount") == js_math_round((997.50 - 199.50) * 100) / 100
  assert_balanced(lines)


async def test_creates_expense_with_eu_reverse_charge(captured: Captured) -> None:
  vat_lines = [vat_line("2645", 1250, 0, "Fiktiv ingående moms"), vat_line("2614", 0, 1250, "Fiktiv utgående moms")]
  await book(
    make_transaction(amount=-5000, description="EU SaaS service"), make_mapping_result(debit_account="5410", credit_account="1930", vat_lines=vat_lines)
  )
  lines = captured.input["lines"]
  assert amt(lines, "2645", "debit_amount") == 1250
  assert amt(lines, "2614", "credit_amount") == 1250
  assert amt(lines, "5410", "debit_amount") == 5000
  assert amt(lines, "1930", "credit_amount") == 5000
  assert_balanced(lines)


async def test_creates_income_entry_without_vat(captured: Captured) -> None:
  await book(make_transaction(amount=8000, description="Export revenue"), make_mapping_result(debit_account="1930", credit_account="3001", vat_lines=[]))
  lines = captured.input["lines"]
  assert len(lines) == 2
  assert amt(lines, "1930", "debit_amount") == 8000
  assert amt(lines, "3001", "credit_amount") == 8000
  assert_balanced(lines)


async def test_creates_income_entry_with_output_vat(captured: Captured) -> None:
  mapping = make_mapping_result(debit_account="1930", credit_account="3001", vat_lines=[vat_line("2611", 0, 2500, "Utgående moms 25%")])
  await book(make_transaction(amount=12500, description="Sales income"), mapping)
  lines = captured.input["lines"]
  assert amt(lines, "1930", "debit_amount") == 12500
  assert amt(lines, "3001", "credit_amount") == 10000
  assert amt(lines, "2611", "credit_amount") == 2500
  assert_balanced(lines)


async def test_handles_vat_rounding_precision_on_income(captured: Captured) -> None:
  mapping = make_mapping_result(debit_account="1930", credit_account="3001", vat_lines=[vat_line("2611", 0, 66.67, "Utgående moms 25%")])
  await book(make_transaction(amount=333.33, description="Small sale"), mapping)
  lines = captured.input["lines"]
  assert amt(lines, "3001", "credit_amount") == js_math_round((333.33 - 66.67) * 100) / 100
  assert_balanced(lines)


async def test_adds_currency_metadata_to_1930_for_an_eur_expense(captured: Captured) -> None:
  tx = make_transaction(amount=-100, currency="EUR", amount_sek=None, exchange_rate=11.50, description="EUR purchase")
  await book(tx, make_mapping_result(debit_account="5410", credit_account="1930", vat_lines=[]))
  lines = captured.input["lines"]
  credit1930 = line(lines, "1930")
  assert credit1930["currency"] == "EUR"
  assert credit1930["amount_in_currency"] == 100
  assert credit1930["exchange_rate"] == 11.50
  assert amt(lines, "1930", "credit_amount") == 1150
  assert amt(lines, "5410", "debit_amount") == 1150
  assert_balanced(lines)


async def test_sek_transaction_has_no_currency_metadata(captured: Captured) -> None:
  await book(make_transaction(amount=-500, currency="SEK"), make_mapping_result())
  for row in captured.input["lines"]:
    assert row.get("currency") is None
    assert row.get("amount_in_currency") is None
    assert row.get("exchange_rate") is None


async def test_sets_source_type_and_source_id(captured: Captured) -> None:
  await book(make_transaction(id="tx-abc-123", amount=-100), make_mapping_result())
  assert captured.input["source_type"] == "bank_transaction"
  assert captured.input["source_id"] == "tx-abc-123"


async def _cash_account(session: AsyncSession, company: UUID, series: str | None) -> str:
  account_id = await insert_cash_account(session, company, "1930")
  await session.execute(text("UPDATE cash_accounts SET voucher_series = :s WHERE id = :id"), {"s": series, "id": account_id})
  return str(account_id)


async def test_books_into_the_cash_accounts_verifikationsserie(captured: Captured, session: AsyncSession, company: UUID) -> None:
  account_id = await _cash_account(session, company, "M")
  await book(make_transaction(amount=-100, cash_account_id=account_id), make_mapping_result(), session=session, company_id=company)
  assert captured.input["voucher_series"] == "M"


async def test_omits_voucher_series_when_the_account_has_no_override(captured: Captured, session: AsyncSession, company: UUID) -> None:
  account_id = await _cash_account(session, company, None)
  await book(make_transaction(amount=-100, cash_account_id=account_id), make_mapping_result(), session=session, company_id=company)
  assert "voucher_series" not in captured.input


async def test_uses_transaction_date_as_entry_date(captured: Captured) -> None:
  await book(make_transaction(date="2024-09-15", amount=-100), make_mapping_result())
  assert captured.input["entry_date"] == "2024-09-15"


# createTransactionJournalEntry: pre-FY clamp (#1825)


async def _first_period(session: AsyncSession, company: UUID, user_id: UUID, start: str = "2026-05-12", **flags: bool) -> str:
  return str(await insert_period(session, company, user_id, start, "2027-04-30", **flags))


async def test_books_a_pre_fy_date_into_the_earliest_open_period_on_its_first_day(captured: Captured, session: AsyncSession, company: UUID, user: Any) -> None:
  captured.period = None
  period_id = await _first_period(session, company, user.id)
  tx = make_transaction(date="2026-03-10", amount=25000, description="Insättning aktiekapital")
  result = await book(tx, make_mapping_result(debit_account="1930", credit_account="2081"), session=session, company_id=company)
  assert result is not None
  assert len(captured.inputs) == 1
  input_ = captured.input
  assert input_["fiscal_period_id"] == period_id
  assert input_["entry_date"] == "2026-05-12"
  assert input_["description"] == "Insättning aktiekapital · Affärshändelse 2026-03-10, bokförd på räkenskapsårets första dag"
  assert input_["source_type"] == "bank_transaction"
  assert input_["source_id"] == tx["id"]


async def test_keeps_the_notes_and_the_clamp_note_in_the_composed_description(captured: Captured, session: AsyncSession, company: UUID, user: Any) -> None:
  captured.period = None
  await _first_period(session, company, user.id)
  tx = make_transaction(date="2026-03-10", amount=25000, description="Insättning")
  await book(tx, make_mapping_result(debit_account="1930", credit_account="2081"), "Aktiekapital enligt stiftelseurkund", session=session, company_id=company)
  assert captured.input["description"] == (
    "Insättning · Aktiekapital enligt stiftelseurkund · Affärshändelse 2026-03-10, bokförd på räkenskapsårets första dag"
  )


async def test_does_not_clamp_inside_or_after_existing_periods(captured: Captured, session: AsyncSession, company: UUID, user: Any) -> None:
  captured.period = None
  await insert_period(session, company, user.id, "2025-01-01", "2025-12-31")
  result = await book(make_transaction(date="2026-03-10", amount=-100), make_mapping_result(), session=session, company_id=company)
  assert result is None
  assert captured.inputs == []


async def test_returns_null_when_the_earliest_period_is_closed(captured: Captured, session: AsyncSession, company: UUID, user: Any) -> None:
  captured.period = None
  await _first_period(session, company, user.id, is_closed=True)
  assert await book(make_transaction(date="2026-03-10", amount=-100), make_mapping_result(), session=session, company_id=company) is None
  assert captured.inputs == []


async def test_returns_null_when_the_earliest_period_is_locked(captured: Captured, session: AsyncSession, company: UUID, user: Any) -> None:
  captured.period = None
  await _first_period(session, company, user.id, locked=True)
  assert await book(make_transaction(date="2026-03-10", amount=-100), make_mapping_result(), session=session, company_id=company) is None
  assert captured.inputs == []


async def test_never_queries_fiscal_periods_when_the_date_has_an_open_period(captured: Captured) -> None:
  # A None session: any query would raise, proving the clamp path is dormant.
  await book(make_transaction(date="2026-07-01", amount=-100), make_mapping_result())
  assert captured.input["entry_date"] == "2026-07-01"
  assert captured.input["fiscal_period_id"] == "period-1"


# buildTransactionEntryLines


async def test_nets_the_cost_line_against_input_vat_with_ore_precision(captured: Captured) -> None:
  mapping = make_mapping_result(debit_account="5420", credit_account="1930", vat_lines=[vat_line("2641", 62.51, 0, "Ingående moms (enligt underlag)")])
  lines = build_transaction_entry_lines(make_transaction(amount=-312.53, description="Mjukvaruabonnemang"), mapping)
  assert len(lines) == 3
  assert amt(lines, "5420", "debit_amount") == 250.02
  assert amt(lines, "2641", "debit_amount") == 62.51
  assert amt(lines, "1930", "credit_amount") == 312.53
  assert_balanced(lines)


async def test_matches_the_lines_create_transaction_journal_entry_posts(captured: Captured) -> None:
  tx = make_transaction(amount=-1250, description="Software license")
  mapping = make_mapping_result(debit_account="5420", credit_account="1930", vat_lines=[vat_line("2641", 250, 0, "Ingående moms 25%")])
  preview_lines = build_transaction_entry_lines(tx, mapping)
  await book(tx, mapping)
  assert preview_lines == captured.input["lines"]


async def test_throws_invalid_mapping_result_error_on_missing_accounts(captured: Captured) -> None:
  tx = make_transaction()
  with pytest.raises(InvalidMappingResultError, match="Invalid mapping result"):
    build_transaction_entry_lines(tx, make_mapping_result(debit_account=""))
  with pytest.raises(InvalidMappingResultError, match="Invalid mapping result"):
    build_transaction_entry_lines(tx, make_mapping_result(credit_account=""))


async def test_nets_sek_vat_against_the_sek_gross_for_foreign_income(captured: Captured) -> None:
  tx = make_transaction(amount=79.34, currency="USD", amount_sek=754.52, exchange_rate=9.51, description="STRIPE PAYOUT")
  mapping = make_mapping_result(debit_account="1930", credit_account="3001", vat_lines=[vat_line("2611", 0, 150.92, "Utgående moms (enligt underlag)")])
  lines = build_transaction_entry_lines(tx, mapping)
  assert amt(lines, "1930", "debit_amount") == 754.52
  assert amt(lines, "3001", "credit_amount") == 603.6
  assert amt(lines, "2611", "credit_amount") == 150.92
  assert_balanced(lines)


CUSTOMER_REFUND = {
  "debit_account": "3001",
  "credit_account": "1686",
  "vat_lines": [vat_line("2611", 25, 0, "Återföring utgående moms 25%")],
}


@ENTRIES_HEAD
async def test_nets_the_revenue_line_against_utgaende_moms_taken_back_on_a_refund_to_a_customer() -> None:
  # crm#1136: a refund to a customer debits the revenue account and the utgående moms it carried. The money-out branch
  # used to take only 2641 off the business line, so a 26x1 debit sat on top of the gross: 150 debit against 125 credit,
  # an entry the balance trigger refuses.
  lines = build_transaction_entry_lines(make_transaction(amount=-125, description="Återbetalning kund"), make_mapping_result(**CUSTOMER_REFUND))
  assert [[row["account_number"], to_double(row["debit_amount"]), to_double(row["credit_amount"])] for row in lines] == [
    ["2611", 25, 0],
    ["3001", 100, 0],
    ["1686", 0, 125],
  ]
  assert_balanced(lines)


async def test_keeps_the_gross_on_the_cost_line_beside_a_reverse_charge_set() -> None:
  # The set nets to zero.
  mapping = make_mapping_result(
    debit_account="6540",
    credit_account="1930",
    vat_lines=[
      vat_line("2645", 250, 0, "Fiktiv ingående moms"),
      vat_line("2614", 0, 250, "Fiktiv utgående moms"),
      vat_line("4535", 1000, 0, "Basbelopp"),
      vat_line("4598", 0, 1000, "Motkonto"),
    ],
  )
  lines = build_transaction_entry_lines(make_transaction(amount=-1000, description="EU SaaS"), mapping)
  assert amt(lines, "6540", "debit_amount") == 1000
  assert amt(lines, "1930", "credit_amount") == 1000
  assert_balanced(lines)


@ENTRIES_HEAD
async def test_books_the_refund_on_the_bank_ledger_named_in_the_source_snapshot(captured: Captured) -> None:
  # Money out credits it.
  tx = make_transaction(amount=-125, description="Återbetalning kund")
  await book(tx, make_mapping_result(**CUSTOMER_REFUND))
  context = captured.input["bank_booking_context"][0]
  assert (context["transaction_id"], context["settlement_account"], context["amount"]) == (tx["id"], "1686", -125)
  assert_balanced(captured.input["lines"])


# buildTransactionEntryLines: a foreign row needs a SEK value. Agent feedback seq 887729: a foreign row with neither
# amount_sek nor exchange_rate was booked with the foreign figure as kronor (the lenient resolver's fallback). It is
# refused, at preview and at commit alike.


def rateless_cad() -> dict[str, Any]:
  return make_transaction(id="tx-cad", amount=-200, currency="CAD", amount_sek=None, exchange_rate=None, date="2026-09-30", description="Card purchase")


PRIVATE = {"debit_account": "2013", "credit_account": "1930", "default_private": True}


@MISSING_SEK_HEAD
async def test_refuses_the_preview_lines_with_tx_missing_sek_value() -> None:
  with pytest.raises(TransactionMissingSekValueError) as raised:
    build_transaction_entry_lines(rateless_cad(), make_mapping_result(**PRIVATE))
  error: Any = raised.value
  assert (error.code, error.transactionId, error.currency, error.date) == ("TX_MISSING_SEK_VALUE", "tx-cad", "CAD", "2026-09-30")


@MISSING_SEK_HEAD
async def test_refuses_the_commit_before_any_journal_entry_is_created(captured: Captured) -> None:
  with pytest.raises(TransactionMissingSekValueError):
    await book(rateless_cad(), make_mapping_result(**PRIVATE))
  assert captured.inputs == []
  assert captured.period_lookups == []


@MISSING_SEK_HEAD
async def test_refuses_every_branch_not_only_the_private_one() -> None:
  # income without VAT
  tx = make_transaction(amount=200, currency="CAD", amount_sek=None, exchange_rate=None)
  with pytest.raises(TransactionMissingSekValueError):
    build_transaction_entry_lines(tx, make_mapping_result(debit_account="1930", credit_account="3900"))


async def test_books_a_eur_row_with_amount_sek_in_kronor_the_foreign_amount_only_as_metadata(captured: Captured) -> None:
  tx = make_transaction(amount=-100, currency="EUR", amount_sek=-1148.5, exchange_rate=11.485, description="EUR purchase")
  await book(tx, make_mapping_result(debit_account="6991", credit_account="1930"))
  lines = captured.input["lines"]
  assert amt(lines, "6991", "debit_amount") == 1148.5
  assert amt(lines, "1930", "credit_amount") == 1148.5
  assert line(lines, "1930")["currency"] == "EUR"
  assert to_double(line(lines, "1930")["amount_in_currency"]) == 100
  assert_balanced(lines)


async def test_leaves_a_sek_row_and_a_legacy_null_currency_row_untouched() -> None:
  for currency in ("SEK", None):
    lines = build_transaction_entry_lines(make_transaction(amount=-200, currency=currency), make_mapping_result(debit_account="6991", credit_account="1930"))
    assert amt(lines, "1930", "credit_amount") == 200


# buildDomesticExpenseLines


async def test_domestic_25_percent_vat_gives_3_lines() -> None:
  lines = build_domestic_expense_lines(1250, "5410", "Office supplies", 0.25)
  assert len(lines) == 3
  assert amt(lines, "5410", "debit_amount") == 1000
  assert amt(lines, "2641", "debit_amount") == 250
  assert amt(lines, "1930", "credit_amount") == 1250
  assert_balanced(lines)


async def test_domestic_12_percent_vat_gives_correct_amounts() -> None:
  lines = build_domestic_expense_lines(1120, "5400", "Food supplies", 0.12)
  assert len(lines) == 3
  assert amt(lines, "5400", "debit_amount") == 1000
  assert amt(lines, "2641", "debit_amount") == 120
  assert amt(lines, "1930", "credit_amount") == 1120
  assert_balanced(lines)


async def test_domestic_vat_rate_0_gives_2_lines_and_no_2641() -> None:
  lines = build_domestic_expense_lines(500, "5410", "No VAT expense", 0)
  assert len(lines) == 2
  assert amt(lines, "5410", "debit_amount") == 500
  assert amt(lines, "1930", "credit_amount") == 500
  assert maybe_line(lines, "2641") is None
  assert sum(row["debit_amount"] for row in lines) == sum(row["credit_amount"] for row in lines)


async def test_domestic_negative_amount_uses_abs() -> None:
  lines = build_domestic_expense_lines(-750, "5410", "Negative test", 0)
  assert len(lines) == 2
  assert amt(lines, "5410", "debit_amount") == 750
  assert amt(lines, "1930", "credit_amount") == 750
  for row in lines:
    assert row["debit_amount"] >= 0
    assert row["credit_amount"] >= 0


# createTransactionJournalEntry: dimensions propagation (PR7)


async def test_dimensions_expense_tags_only_the_business_debit_line(captured: Captured) -> None:
  mapping = make_mapping_result(
    debit_account="5410", credit_account="1930", vat_lines=[vat_line("2641", 250, 0, "Ingående moms 25%")], dimensions={"1": "KS01", "6": "P001"}
  )
  await book(make_transaction(amount=-1250, description="Software license"), mapping)
  lines = captured.input["lines"]
  assert line(lines, "5410")["dimensions"] == {"1": "KS01", "6": "P001"}
  assert line(lines, "2641").get("dimensions") is None
  assert line(lines, "1930").get("dimensions") is None


async def test_dimensions_income_tags_only_the_revenue_credit_line(captured: Captured) -> None:
  mapping = make_mapping_result(
    debit_account="1930", credit_account="3001", vat_lines=[vat_line("2611", 0, 2500, "Utgående moms 25%")], dimensions={"6": "P001"}
  )
  await book(make_transaction(amount=12500, description="Sales income"), mapping)
  lines = captured.input["lines"]
  assert line(lines, "3001")["dimensions"] == {"6": "P001"}
  assert line(lines, "2611").get("dimensions") is None
  assert line(lines, "1930").get("dimensions") is None


async def test_dimensions_all_lines_complete_unmarked_lines_keep_only_their_own_bag(captured: Captured) -> None:
  vat_lines = [vat_line("5410", 1000, 0, "Kostnad", dimensions={"6": "P001"}), vat_line("2641", 250, 0, "Ingående moms")]
  mapping = make_mapping_result(debit_account="5410", credit_account="1930", all_lines_complete=True, vat_lines=vat_lines, dimensions={"1": "LEAK"})
  await book(make_transaction(amount=-1250, description="Multi-line pattern"), mapping)
  lines = captured.input["lines"]
  assert len(lines) == 3
  assert line(lines, "5410")["dimensions"] == {"6": "P001"}
  assert line(lines, "2641").get("dimensions") is None
  assert line(lines, "1930").get("dimensions") is None
  assert_balanced(lines)


async def test_dimensions_all_lines_complete_income_per_line_bags_authoritative(captured: Captured) -> None:
  vat_lines = [vat_line("3001", 0, 10000, "Försäljning", dimensions={"1": "KS01"}), vat_line("2611", 0, 2500, "Utgående moms")]
  mapping = make_mapping_result(debit_account="1930", credit_account="3001", all_lines_complete=True, vat_lines=vat_lines, dimensions={"1": "LEAK"})
  await book(make_transaction(amount=12500, description="Multi-line income"), mapping)
  lines = captured.input["lines"]
  assert line(lines, "3001")["dimensions"] == {"1": "KS01"}
  assert line(lines, "2611").get("dimensions") is None
  assert line(lines, "1930").get("dimensions") is None


async def test_dimensions_all_lines_complete_explicit_bag_overrides_per_key_on_business_lines(captured: Captured) -> None:
  vat_lines = [
    vat_line("2641", 250, 0, "Ingående moms"),
    vat_line("5410", 600, 0, "Kostnad", business_line=True, dimensions={"1": "KS01", "6": "P001"}),
    vat_line("6110", 400, 0, "Kontor", business_line=True),
  ]
  mapping = make_mapping_result(debit_account="5410", credit_account="1930", all_lines_complete=True, vat_lines=vat_lines, dimensions={"6": "P002"})
  await book(make_transaction(amount=-1250, description="Multi-line pattern"), mapping)
  lines = captured.input["lines"]
  assert line(lines, "5410")["dimensions"] == {"1": "KS01", "6": "P002"}
  assert line(lines, "6110")["dimensions"] == {"6": "P002"}
  assert line(lines, "2641").get("dimensions") is None
  assert line(lines, "1930").get("dimensions") is None
  assert_balanced(lines)


async def test_dimensions_all_lines_complete_without_explicit_bag_keeps_learned_bags(captured: Captured) -> None:
  vat_lines = [vat_line("3001", 0, 10000, "Försäljning", business_line=True, dimensions={"1": "KS01"}), vat_line("2611", 0, 2500, "Utgående moms")]
  mapping = make_mapping_result(debit_account="1930", credit_account="3001", all_lines_complete=True, vat_lines=vat_lines)
  await book(make_transaction(amount=12500, description="Multi-line income"), mapping)
  lines = captured.input["lines"]
  assert line(lines, "3001")["dimensions"] == {"1": "KS01"}
  assert line(lines, "2611").get("dimensions") is None


async def test_dimensions_default_private_path_never_tags(captured: Captured) -> None:
  mapping = make_mapping_result(debit_account="2013", credit_account="1930", default_private=True, dimensions={"1": "KS01"})
  await book(make_transaction(amount=-500, description="Lunch privat"), mapping)
  for row in captured.input["lines"]:
    assert row.get("dimensions") is None


async def test_dimensions_no_bag_on_the_mapping_leaves_the_business_line_untagged(captured: Captured) -> None:
  await book(make_transaction(amount=-299), make_mapping_result(debit_account="5410", credit_account="1930"))
  for row in captured.input["lines"]:
    assert row.get("dimensions") is None


# buildTransactionEntryLines: the business line carries the bag in every branch

BAG = {"1": "KS01", "6": "P001"}


def _v(account: str, debit: float, credit: float, **extra: Any) -> dict[str, Any]:
  return vat_line(account, debit, credit, account, **extra)


BRANCHES: list[Any] = [
  ("expense with input VAT", -1250, {"debit_account": "5410", "credit_account": "1930", "vat_lines": [_v("2641", 250, 0)]}, "5410"),
  ("expense without VAT", -1000, {"debit_account": "5410", "credit_account": "1930", "vat_lines": []}, "5410"),
  (
    "expense with reverse charge (fiktiv moms and basis pair)",
    -1000,
    {"debit_account": "6540", "credit_account": "1930", "vat_lines": [_v("2645", 250, 0), _v("2614", 0, 250), _v("4535", 1000, 0), _v("4598", 0, 1000)]},
    "6540",
  ),
  pytest.param(
    "refund to a customer (revenue and output VAT debited)",
    -1250,
    {"debit_account": "3001", "credit_account": "1930", "vat_lines": [_v("2611", 250, 0)]},
    "3001",
    marks=ENTRIES_HEAD,
  ),
  (
    "refund from a supplier (cost and input VAT credited)",
    1250,
    {"debit_account": "1930", "credit_account": "5410", "vat_lines": [_v("2641", 0, 250)]},
    "5410",
  ),
  ("income with output VAT", 12500, {"debit_account": "1930", "credit_account": "3001", "vat_lines": [_v("2611", 0, 2500)]}, "3001"),
  ("income without VAT (not VAT-registered, or exempt income)", 10000, {"debit_account": "1930", "credit_account": "3004", "vat_lines": []}, "3004"),
  (
    "income mirroring a reverse-charge refund",
    1000,
    {"debit_account": "1930", "credit_account": "6540", "vat_lines": [_v("2645", 0, 250), _v("2614", 250, 0)]},
    "6540",
  ),
  (
    "multi-line pattern expense (business, VAT and rounding lines)",
    -1250,
    {
      "debit_account": "5410",
      "credit_account": "1930",
      "all_lines_complete": True,
      "vat_lines": [_v("2641", 250, 0), _v("5410", 999.99, 0, business_line=True), _v("3740", 0.01, 0)],
    },
    "5410",
  ),
  (
    "multi-line pattern income",
    12500,
    {
      "debit_account": "1930",
      "credit_account": "3001",
      "all_lines_complete": True,
      "vat_lines": [_v("3001", 0, 10000, business_line=True), _v("2611", 0, 2500)],
    },
    "3001",
  ),
]


@pytest.mark.parametrize(("branch", "amount", "mapping", "business"), BRANCHES, ids=[b.values[0] if hasattr(b, "values") else b[0] for b in BRANCHES])
async def test_the_business_line_carries_the_bag_in_every_branch(branch: str, amount: float, mapping: dict[str, Any], business: str) -> None:
  lines = build_transaction_entry_lines(make_transaction(amount=amount, description="Rad"), make_mapping_result(**mapping, dimensions=BAG))
  business_lines = [row for row in lines if row["account_number"] == business]
  assert len(business_lines) == 1
  assert business_lines[0]["dimensions"] == BAG
  for row in lines:
    if row["account_number"] != business:
      assert row.get("dimensions") is None, f"line {row['account_number']}"
  assert_balanced(lines)
