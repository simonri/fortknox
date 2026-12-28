"""CSV renditions of the key reports for the full archive (port of src/lib/reports/archive-csv.ts), for Swedish Excel: semicolons,
decimal comma, CRLF line ends, and a UTF-8 BOM so å, ä and ö survive."""

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from api.bookkeeping.voucher_series_resolver import format_voucher
from api.salary.js_format import js_to_fixed

type _Row = Sequence[Any]

_BOM = "\ufeff"
_STATEMENT_HEADER = ("Rubrik", "Konto", "Benämning", "Belopp")
_BALANCE_COLUMNS = ("opening_debit", "opening_credit", "period_debit", "period_credit", "closing_debit", "closing_credit")


def _field(value: Any) -> str:
  if value is None:
    return ""
  if not isinstance(value, str):
    return js_to_fixed(float(value), 2).replace(".", ",")
  return '"' + value.replace('"', '""') + '"' if re.search(r'[";\r\n]', value) else value


def _csv(rows: Iterable[_Row]) -> str:
  return _BOM + "".join(";".join(map(_field, row)) + "\r\n" for row in rows)


def trial_balance_to_csv(report: Mapping[str, Any]) -> str:
  """trialBalanceToCsv: `report` is {rows, totalDebit, totalCredit}."""
  return _csv(
    [
      ("Konto", "Benämning", "IB debet", "IB kredit", "Period debet", "Period kredit", "UB debet", "UB kredit"),
      *((row["account_number"], row["account_name"], *(row[column] for column in _BALANCE_COLUMNS)) for row in report["rows"]),
      ("Summa", "", None, None, report["totalDebit"], report["totalCredit"], None, None),
    ]
  )


def _section_rows(sections: Iterable[Mapping[str, Any]]) -> Iterable[_Row]:
  for section in sections:
    for row in section["rows"]:
      yield section["title"], row["account_number"], row["account_name"], row["amount"]
    yield f"Summa {section['title'].lower()}", "", "", section["subtotal"]


def income_statement_to_csv(report: Mapping[str, Any]) -> str:
  return _csv(
    [
      _STATEMENT_HEADER,
      *_section_rows(report["revenue_sections"]),
      ("Summa intäkter", "", "", report["total_revenue"]),
      *_section_rows(report["expense_sections"]),
      ("Summa kostnader", "", "", report["total_expenses"]),
      *_section_rows(report["financial_sections"]),
      ("Summa finansiella poster", "", "", report["total_financial"]),
      ("Årets resultat", "", "", report["net_result"]),
    ]
  )


def balance_sheet_to_csv(report: Mapping[str, Any]) -> str:
  return _csv(
    [
      _STATEMENT_HEADER,
      *_section_rows(report["asset_sections"]),
      ("Summa tillgångar", "", "", report["total_assets"]),
      *_section_rows(report["equity_liability_sections"]),
      ("Summa eget kapital och skulder", "", "", report["total_equity_liabilities"]),
    ]
  )


def general_ledger_to_csv(report: Mapping[str, Any]) -> str:
  rows: list[_Row] = [("Konto", "Benämning", "Datum", "Verifikat", "Beskrivning", "Debet", "Kredit", "Saldo")]
  for account in report["accounts"]:
    konto = account["account_number"], account["account_name"]
    rows.append((*konto, "", "", "Ingående balans", None, None, account["opening_balance"]))
    rows += [(*konto, line["date"], format_voucher(line), line["description"], line["debit"], line["credit"], line["balance"]) for line in account["lines"]]
    rows.append((*konto, "", "", "Utgående balans", account["total_debit"], account["total_credit"], account["closing_balance"]))
  return _csv(rows)
