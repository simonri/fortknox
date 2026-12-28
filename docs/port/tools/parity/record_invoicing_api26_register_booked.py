"""Re-record the invoicing.api.26 parity fixtures of the booked-invoice registration from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                        # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_invoicing_api26_register_booked.py   # writes the *.expected.json.gz files

lib/invoices/register-booked-invoice.ts (through invoicing_api26_register_booked_oracle.ts): what a verifikat's lines give
(the receivable's net, currency and amount in euro, the sale's moms) over seeded verifikat, the plan with every refusal and
warning, and the issues of the tool's arguments.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/invoicing"

_REVENUE = ["3001", "3001", "3002", "3003", "3004", "3100", "3231", "3232", "3305", "3308", "3105", "3740"]
_VAT = ["2611", "2611", "2611", "2621", "2631", "2614", "2615", "2645", "2616", "2618"]
_AMOUNTS = [0, 0.01, 0.25, 17.55, 99.99, 100, 249.95, 1000, 1234.56, 10000]
_CURRENCIES = [None, "SEK", " sek ", "SEK", "SEK", "EUR", " eur", "USD"]


def line(account: str, debit: float, credit: float, **extra: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, **extra}


def shape_cases() -> list[list[Any]]:
  rng = random.Random(1302)
  out: list[list[Any]] = [[[], 100]]
  for _ in range(900):
    rate = rng.choice([25, 12, 6])
    net = rng.choice(_AMOUNTS)
    vat = round(net * rate / 100 + rng.choice([0, 0, 0, 0.5, 1, 1.01, -1]), 2)
    total = round(net + vat, 2)
    lines = [
      line("1510", total, 0, currency=rng.choice(_CURRENCIES), amount_in_currency=rng.choice([None, 125, -80.5]), exchange_rate=rng.choice([None, 0, 11.4]))
    ]
    lines.append(line({25: "3001", 12: "3002", 6: "3003"}[rate], 0, net))
    if rng.random() < 0.8:
      lines.append(line({25: "2611", 12: "2621", 6: "2631"}[rate], 0, vat))
    for _ in range(rng.choice([0, 0, 0, 1, 2])):
      amount = rng.choice(_AMOUNTS)
      debit, credit = (amount, 0) if rng.random() < 0.3 else (0, amount)
      lines.append(
        line(
          rng.choice(_REVENUE + _VAT + ["1510", "1519"]),
          debit,
          credit,
          currency=rng.choice(_CURRENCIES),
          amount_in_currency=rng.choice([None, 10]),
          exchange_rate=rng.choice([None, 11.4, 11.5]),
        )
      )
    rng.shuffle(lines)
    out.append([lines, rng.choice([total, total, total, 1000, 0.01])])
  return out


_VOUCHER = {
  "id": "44444444-4444-4444-8444-444444444444",
  "voucher_series": "B",
  "voucher_number": 45,
  "entry_date": "2026-03-02",
  "description": "Kundfaktura 1023 Testkund AB",
  "status": "posted",
  "source_type": "import",
}
_CUSTOMER = "33333333-3333-4333-8333-333333333333"
_SETTINGS = {"invoice_prefix": None, "next_invoice_number": 2001, "send_invoice_reminders": True, "accounting_method": "accrual"}
_BOOKS: dict[str, Any] = {
  "customer": {"id": _CUSTOMER, "name": "Testkund AB", "email": None},
  "settings": _SETTINGS,
  "number": [],
  "holder": [],
  "issued": [],
  "voucher": _VOUCHER,
  "lines": [line("1510", 12500, 0), line("3001", 0, 10000), line("2611", 0, 2500)],
}
_INPUT: dict[str, Any] = {
  "mode": "register_booked",
  "customer_id": _CUSTOMER,
  "invoice_number": "1023",
  "invoice_date": "2026-03-02",
  "due_date": "2026-04-01",
  "journal_entry_id": _VOUCHER["id"],
  "total": 12500,
  "remaining_amount": 12500,
}
_ROW: dict[str, Any] = {
  "id": "o",
  "customer_id": _CUSTOMER,
  "invoice_date": "2026-03-01",
  "due_date": "2026-03-31",
  "status": "sent",
  "document_type": "invoice",
  "currency": "SEK",
  "exchange_rate": None,
  "total": 12500,
  "total_sek": 12500,
  "subtotal": 10000,
  "subtotal_sek": 10000,
  "vat_amount": 2500,
  "vat_amount_sek": 2500,
  "vat_rate": 25,
  "vat_treatment": "standard_25",
  "moms_ruta": "05",
  "reverse_charge_text": None,
  "paid_amount": 0,
  "remaining_amount": 12500,
  "journal_entry_id": None,
}


def _foreign(sek: float, amount: float | None, rate: float | None, currency: str = "EUR", revenue: str = "3308") -> list[dict[str, Any]]:
  return [line("1510", sek, 0, currency=currency, amount_in_currency=amount, exchange_rate=rate), line(revenue, 0, sek)]


def _given(total: float, **extra: Any) -> dict[str, Any]:
  return {"total": total, "remaining_amount": total, **extra}


def plan_cases() -> list[list[Any]]:
  euro = {"currency": "EUR"}
  taxed_euro = [line("1510", 1425, 0, currency="EUR", amount_in_currency=125, exchange_rate=11.4), line("3001", 0, 1140), line("2611", 0, 285)]
  variants: list[tuple[dict[str, Any], dict[str, Any]]] = [
    ({}, {}),
    ({"customer": {"id": "c", "name": None, "email": None}, "settings": None}, {}),
    ({}, {"remaining_amount": 5000, "balance_as_of": "2026-03-31"}),
    ({}, {"balance_as_of": "2026-03-31"}),
    ({"settings": {**_SETTINGS, "accounting_method": "cash"}}, {}),
    ({}, {"currency": "SEK"}),
    ({}, {"currency": "PLN"}),
    ({}, euro),
    ({"customer": None}, {}),
    # The number, its series and its other spelling.
    ({"settings": {**_SETTINGS, "next_invoice_number": 1023}}, {}),
    ({"settings": {**_SETTINGS, "next_invoice_number": 1024}}, {}),
    ({"settings": {**_SETTINGS, "next_invoice_number": None}}, {}),
    ({"settings": {**_SETTINGS, "invoice_prefix": "F", "next_invoice_number": 1}}, {}),
    ({"settings": {**_SETTINGS, "invoice_prefix": "F", "next_invoice_number": 7}}, {"invoice_number": "F0012"}),
    ({"issued": [{"id": "i"}]}, {"invoice_number": "12"}),
    ({"issued": [{"id": "i"}]}, {"invoice_number": "0012"}),
    ({"issued": [{"id": "i"}]}, {"invoice_number": "012"}),
    ({"settings": {**_SETTINGS, "invoice_prefix": "F"}, "issued": [{"id": "i"}]}, {"invoice_number": "F12"}),
    # The verifikat.
    ({"voucher": None}, {}),
    ({"voucher": {**_VOUCHER, "status": "draft", "voucher_number": None}}, {}),
    ({"voucher": {**_VOUCHER, "status": "reversed", "voucher_series": None}}, {}),
    ({"voucher": {**_VOUCHER, "source_type": "opening_balance"}}, {}),
    ({"voucher": {**_VOUCHER, "source_type": "storno"}}, {}),
    ({"voucher": {**_VOUCHER, "source_type": "year_end"}}, {}),
    ({"voucher": {**_VOUCHER, "source_type": None}}, {}),
    ({"voucher": {**_VOUCHER, "description": None}}, {}),
    ({"voucher": {**_VOUCHER, "description": "Faktura 11023"}}, {}),
    ({"voucher": {**_VOUCHER, "entry_date": "2026-02-15"}}, {}),
    ({"voucher": {**_VOUCHER, "entry_date": "2026-06-01"}}, {}),
    ({"holder": [{"id": "h", "invoice_number": "1022"}]}, {}),
    ({"holder": [{"id": "h", "invoice_number": None}]}, {}),
    # Its lines.
    ({"lines": []}, {}),
    ({"lines": [line("1930", 12500, 0), line("1510", 0, 12500)]}, {}),
    ({"lines": _foreign(12500, 1000, 12.5, "eur")}, {}),
    ({"lines": [line("1510", 1250.5, 0), line("3001", 0, 1000.4), line("2611", 0, 250.1)]}, {}),
    ({"lines": [line("1510", 1250.5, 0), line("3001", 0, 1000.4), line("2611", 0, 250.1)]}, _given(1250.5)),
    ({"lines": [line("1510", 8500, 0), line("1513", 4000, 0), line("3001", 0, 10000), line("2611", 0, 2500)]}, {}),
    ({"lines": [line("1510", 1000, 0), line("2611", 100, 0), line("3001", 0, 1100)]}, _given(1000)),
    ({"lines": [line("1510", 1000, 0), line("2618", 0, 200), line("3001", 0, 800)]}, _given(1000)),
    ({"lines": [line("1510", 1000, 0), line("2616", 0, 200), line("3211", 0, 800)]}, _given(1000)),
    ({"lines": [line("1510", 1000, 0), line("2611", 0, 100), line("3001", 0, 900)]}, _given(1000)),
    ({"lines": [line("1510", 1000, 0), line("2611", 0, 100), line("2621", 0, 48), line("3001", 0, 852)]}, _given(1000)),
    ({"lines": [line("1510", 1000, 0), line("2611", 0, 100), line("3308", 0, 900)]}, _given(1000)),
    ({"lines": [line("1510", 1000, 0), line("3305", 0, 100), line("3308", 0, 900)]}, _given(1000)),
    ({"lines": [line("1510", 1000, 0), line("3004", 0, 100), line("3308", 0, 900)]}, _given(1000)),
    ({"lines": [line("1510", 1000, 0), line("3107", 0, 1000)]}, _given(1000)),
    ({"lines": [line("1510", 1000, 0), line("3232", 0, 1000)]}, _given(1000)),
    # In another currency.
    ({"lines": _foreign(11482.5, 1000, 11.4825)}, _given(1000, **euro)),
    ({"lines": _foreign(11482.5, 1000, 11.5)}, _given(1000, **euro)),
    ({"lines": _foreign(2377.24, 250, None)}, _given(250, **euro)),
    ({"lines": _foreign(1000.01, 333.33, None)}, _given(333.33, **euro)),
    ({"lines": _foreign(11482.5, None, 11.4825)}, _given(1000, **euro)),
    ({"lines": _foreign(11482.5, 1000, 11.4825, "USD")}, _given(1000, **euro)),
    ({"lines": _foreign(11482.5, 1000, 11.4825)}, _given(1100, **euro)),
    ({"lines": _foreign(5000, 0.01, None)}, _given(0.01, **euro)),
    ({"lines": taxed_euro}, _given(125, **euro)),
    ({"lines": taxed_euro}, {"total": 125, "remaining_amount": 40.4, "balance_as_of": "2026-03-31", **euro}),
    ({"lines": [taxed_euro[0], taxed_euro[1], {**taxed_euro[2], "currency": "EUR", "amount_in_currency": 24.99}]}, _given(125, **euro)),
    ({"lines": [taxed_euro[0], taxed_euro[1], {**taxed_euro[2], "currency": "EUR", "amount_in_currency": 125}]}, _given(125, **euro)),
    # The register already holds the number.
    ({"number": [{**_ROW, "status": "partially_paid", "paid_amount": 2000, "remaining_amount": 10500}]}, {}),
    (
      {
        "number": [
          {
            **_ROW,
            **dict.fromkeys(
              ("document_type", "currency", "total_sek", "subtotal_sek", "vat_amount_sek", "vat_rate", "vat_treatment", "paid_amount", "remaining_amount")
            ),
          }
        ]
      },
      {},
    ),
    ({"number": [_ROW], "settings": {**_SETTINGS, "next_invoice_number": 1}}, {}),
    ({"number": [{**_ROW, "total_sek": 12000.5}]}, {}),
    ({"number": [{**_ROW, "journal_entry_id": "j"}]}, {}),
    ({"number": [{**_ROW, "status": None}]}, {}),
    ({"number": [{**_ROW, "status": "cancelled"}]}, {}),
    ({"number": [{**_ROW, "document_type": "quote"}]}, {}),
    ({"number": [{**_ROW, "customer_id": "x", "currency": "EUR", "total": -12500.5}]}, {}),
    ({"number": [{**_ROW, "customer_id": None}]}, {}),
    (
      {
        "number": [{**_ROW, "currency": "EUR", "exchange_rate": 11.4825, "total": 1000, "total_sek": 11482.5, "subtotal": 1000, "subtotal_sek": None}],
        "lines": _foreign(11482.5, 1000, 11.4825),
      },
      _given(1000, **euro),
    ),
    ({"number": [_ROW], "lines": [line("1510", 12500, 0), line("3108", 0, 12500)]}, {}),
  ]
  return [[{**_BOOKS, **books}, {**_INPUT, **given}] for books, given in variants]


def input_cases() -> list[list[Any]]:
  valid = {k: v for k, v in _INPUT.items() if k not in ("mode", "remaining_amount")}
  overrides: list[dict[str, Any]] = [
    {},
    {"invoice_number": " 1023 ", "currency": " sek "},
    {"invoice_number": "  "},
    {"invoice_number": "7" * 64},
    {"invoice_number": "7" * 65},
    {"customer_id": "s", "journal_entry_id": 1},
    {"invoice_date": "2026-02-30"},
    {"due_date": "2026-03-01"},
    {"total": 0},
    {"total": 100.005},
    {"total": "100"},
    {"currency": "euro"},
    {"remaining_amount": 0},
    {"remaining_amount": 12500.01},
    {"remaining_amount": 5000},
    {"remaining_amount": 5000, "balance_as_of": "2026-03-01"},
    {"remaining_amount": 5000, "balance_as_of": "2099-01-01"},
    {"remaining_amount": 5000, "balance_as_of": "2026-03-31"},
    {"items": []},
  ]
  return [[{**valid, **override}] for override in overrides]


def _record(export: str, all_cases: list[list[Any]], name: str) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": [{"args": args} for args in all_cases]}, f)
  oracle = "parity:invoicing_api26_register_booked_oracle.ts"
  subprocess.run(["node", str(HERE / "run.mjs"), oracle, export, f.name, "--out", str(OUT / f"{name}.expected.json.gz")], check=True)


def main() -> None:
  _record("voucherShape", shape_cases(), "register_booked_invoice_voucher_shape")
  _record("plan", plan_cases(), "register_booked_invoice_plan")
  _record("inputIssues", input_cases(), "register_booked_invoice_input")


if __name__ == "__main__":
  main()
