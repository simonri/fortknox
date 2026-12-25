"""Port of src/lib/reports/__tests__/archive-csv.test.ts."""

from decimal import Decimal
from typing import Any

from api.reports.archive_csv import balance_sheet_to_csv, general_ledger_to_csv, income_statement_to_csv, trial_balance_to_csv

BANK = {
  "account_number": "1930",
  "account_name": "Företagskonto",
  "opening_debit": Decimal(1000),
  "opening_credit": Decimal(0),
  "period_debit": Decimal("500.5"),
  "period_credit": Decimal(200),
  "closing_debit": Decimal("1300.5"),
  "closing_credit": Decimal(0),
}


def section(title: str, account: str, name: str, amount: int) -> dict[str, Any]:
  return {"title": title, "rows": [{"account_number": account, "account_name": name, "amount": Decimal(amount)}], "subtotal": Decimal(amount)}


class TestTrialBalanceToCsv:
  def test_a_bom_semicolons_and_decimal_commas(self) -> None:
    csv = trial_balance_to_csv({"rows": [BANK], "totalDebit": Decimal("500.5"), "totalCredit": Decimal(200)})
    assert csv.split("\r\n") == [
      "\ufeffKonto;Benämning;IB debet;IB kredit;Period debet;Period kredit;UB debet;UB kredit",
      "1930;Företagskonto;1000,00;0,00;500,50;200,00;1300,50;0,00",
      "Summa;;;;500,50;200,00;;",
      "",
    ]

  def test_quotes_fields_with_separators_or_quotes(self) -> None:
    csv = trial_balance_to_csv({"rows": [{**BANK, "account_name": 'Kassa; "extra" konto'}], "totalDebit": 0, "totalCredit": 0})
    assert '1930;"Kassa; ""extra"" konto";' in csv


def test_income_statement_with_subtotals_and_the_result() -> None:
  report = {
    "revenue_sections": [section("Nettoomsättning", "3001", "Försäljning 25%", 100)],
    "total_revenue": 100,
    "expense_sections": [section("Övriga externa kostnader", "6110", "Kontorsmateriel", 40)],
    "total_expenses": 40,
    "financial_sections": [],
    "total_financial": 0,
    "net_result": 60,
  }
  assert income_statement_to_csv(report).removeprefix("\ufeff").splitlines() == [
    "Rubrik;Konto;Benämning;Belopp",
    "Nettoomsättning;3001;Försäljning 25%;100,00",
    "Summa nettoomsättning;;;100,00",
    "Summa intäkter;;;100,00",
    "Övriga externa kostnader;6110;Kontorsmateriel;40,00",
    "Summa övriga externa kostnader;;;40,00",
    "Summa kostnader;;;40,00",
    "Summa finansiella poster;;;0,00",
    "Årets resultat;;;60,00",
  ]


def test_balance_sheet_with_totals() -> None:
  report = {
    "asset_sections": [section("Kassa och bank", "1930", "Företagskonto", 5000)],
    "total_assets": 5000,
    "equity_liability_sections": [section("Eget kapital", "2010", "Eget kapital", 5000)],
    "total_equity_liabilities": 5000,
  }
  assert balance_sheet_to_csv(report).removeprefix("\ufeff").splitlines()[1:] == [
    "Kassa och bank;1930;Företagskonto;5000,00",
    "Summa kassa och bank;;;5000,00",
    "Summa tillgångar;;;5000,00",
    "Eget kapital;2010;Eget kapital;5000,00",
    "Summa eget kapital;;;5000,00",
    "Summa eget kapital och skulder;;;5000,00",
  ]


def test_general_ledger_with_its_vouchers_and_balances() -> None:
  line = {"date": "2024-03-15", "voucher_series": "A", "voucher_number": 17, "description": "Kundbetalning", "debit": 500, "credit": 0, "balance": 1500}
  account = {
    "account_number": "1930",
    "account_name": "Företagskonto",
    "opening_balance": 1000,
    "lines": [line],
    "closing_balance": 1500,
    "total_debit": 500,
    "total_credit": 0,
  }
  assert general_ledger_to_csv({"accounts": [account]}).removeprefix("\ufeff").splitlines() == [
    "Konto;Benämning;Datum;Verifikat;Beskrivning;Debet;Kredit;Saldo",
    "1930;Företagskonto;;;Ingående balans;;;1000,00",
    "1930;Företagskonto;2024-03-15;A17;Kundbetalning;500,00;0,00;1500,00",
    "1930;Företagskonto;;;Utgående balans;500,00;0,00;1500,00",
  ]
