"""Re-record the purchasing.api.10 parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_purchasing_api10.py         # writes the *.expected.json.gz files

lib/supplier-invoices/register-booked.ts (through purchasing_api10_oracle.ts): what a verifikat's lines give (rows, net,
moms, the skuld's net, currency and dimensions) over seeded verifikat, the plan with every refusal and warning, and the
issues of the tool's arguments. It pins the shared rules of lib/invoices/register-booked-rules.ts with them.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/purchasing"

_ACCOUNTS = ["6110", "4010", "4535", "4598", "3740", "2641", "2645", "2647", "2614", "2615", "2625", "2634", "2440", "2440", "2441"]
_REFUSED = ["2650", "2611"]
_AMOUNTS = [0, 0.01, 0.4, 1.1, 99.99, 100, 250, 799.6, 1000, 1234.56, 8000]
_BAGS: list[Any] = [None, {}, {"6": "P1"}, {"1": "KS1", "6": "P1"}, {"06": " P1 ", "1": ""}, {"6": "P2"}]
_TEXTS = [None, "", "  ", "Råvaror", " Faktura 7781 "]
_CURRENCIES = [None, "SEK", " sek ", "SEK", "SEK", "SEK", "SEK", "eur"]


def line(account: str, debit: float, credit: float, **extra: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, **extra}


def shape_cases() -> list[list[Any]]:
  rng = random.Random(1094)
  out: list[list[Any]] = [[[]]]
  for i in range(600):
    lines = []
    for _ in range(rng.randint(1, 8)):
      account = rng.choice(_REFUSED) if i % 10 == 0 and rng.random() < 0.3 else rng.choice(_ACCOUNTS)
      amount = rng.choice(_AMOUNTS)
      debit, credit = (amount, 0) if rng.random() < 0.6 else (0, amount)
      lines.append(line(account, debit, credit, currency=rng.choice(_CURRENCIES), line_description=rng.choice(_TEXTS), dimensions=rng.choice(_BAGS)))
    out.append([lines])
  return out


_PURCHASE = [line("6110", 8000, 0), line("2641", 2000, 0), line("2440", 0, 10000)]
_VOUCHER = {
  "id": "44444444-4444-4444-8444-444444444444",
  "voucher_series": "D",
  "voucher_number": 45,
  "entry_date": "2026-03-02",
  "description": "Leverantörsfaktura 7781 Leverantören AB",
  "status": "posted",
  "source_type": "import",
}
_BOOKS: dict[str, Any] = {
  "supplier": {"id": "s", "name": "Leverantören AB", "archived_at": None},
  "settings": {"accounting_method": "accrual", "next_arrival_number": 501},
  "number": [],
  "reference": [],
  "arrival": [],
  "voucher": _VOUCHER,
  "lines": _PURCHASE,
  "holder": [],
}
_INPUT: dict[str, Any] = {
  "mode": "register_booked",
  "supplier_id": "33333333-3333-4333-8333-333333333333",
  "supplier_invoice_number": "7781",
  "invoice_date": "2026-03-02",
  "due_date": "2026-04-01",
  "journal_entry_id": _VOUCHER["id"],
  "total": 10000,
  "remaining_amount": 10000,
}
_OLDER = [{"id": "o", "invoice_date": "2026-02-02"}]


def _purchase(total: float, net: float, vat: float, payable: str = "2440", **skuld: Any) -> list[dict[str, Any]]:
  return [line("4010", net, 0, line_description="Varor"), line("2641", vat, 0), line(payable, 0, total, **skuld)]


def plan_cases() -> list[list[Any]]:
  variants: list[tuple[dict[str, Any], dict[str, Any]]] = [
    ({}, {}),
    ({"supplier": {"id": "s", "name": None, "archived_at": None}, "settings": None}, {}),
    ({}, {"remaining_amount": 4000, "balance_as_of": "2026-03-31", "payment_reference": "4711"}),
    ({}, {"balance_as_of": "2026-03-31"}),
    ({"settings": {"accounting_method": "cash", "next_arrival_number": 1}}, {}),
    ({}, {"currency": "EUR"}),
    ({"supplier": None}, {}),
    ({"supplier": {"id": "s", "name": "L", "archived_at": "2026-01-01T00:00:00Z"}}, {}),
    ({"number": [{"id": "o", "invoice_date": "2026-03-02"}]}, {}),
    ({"reference": [{"id": "o"}]}, {}),
    ({"number": _OLDER, "reference": [{"id": "r"}]}, {}),
    ({"number": _OLDER}, {}),
    ({"number": _OLDER}, {"payment_reference": "7781"}),
    ({"number": _OLDER}, {"payment_reference": "47110815"}),
    ({}, {"arrival_number": 412}),
    ({"arrival": [{"id": "o"}]}, {"arrival_number": 412}),
    ({}, {"arrival_number": 501}),
    ({"settings": {"accounting_method": None, "next_arrival_number": None}}, {"arrival_number": 1}),
    ({"voucher": None}, {}),
    ({"voucher": {**_VOUCHER, "status": "draft", "voucher_number": None}}, {}),
    ({"voucher": {**_VOUCHER, "status": "reversed", "voucher_series": None}}, {}),
    ({"voucher": {**_VOUCHER, "voucher_series": ""}}, {}),
    ({"voucher": {**_VOUCHER, "source_type": "opening_balance"}}, {}),
    ({"voucher": {**_VOUCHER, "source_type": "storno"}}, {}),
    ({"voucher": {**_VOUCHER, "source_type": "year_end"}}, {}),
    ({"voucher": {**_VOUCHER, "source_type": None}}, {}),
    ({"holder": [{"id": "o", "supplier_invoice_number": "7780", "arrival_number": 7}]}, {}),
    ({"holder": [{"id": "o", "supplier_invoice_number": None, "arrival_number": 7}]}, {}),
    ({"lines": []}, {}),
    ({"lines": _purchase(10000, 8000, 2000, currency="eur")}, {}),
    ({"lines": [line("2440", 10000, 0), line("1930", 0, 10000)]}, {}),
    ({"lines": _purchase(1250.5, 1000.4, 250.1)}, {}),
    ({"lines": _purchase(1250.5, 1000.4, 250.1)}, {"total": 1250.5, "remaining_amount": 0.01, "balance_as_of": "2026-03-02"}),
    ({"lines": [line("6110", 8000, 0), line("2650", 2000, 0), line("2440", 0, 10000)]}, {}),
    ({"lines": _purchase(10000, 8000, 2000, "2441")}, {}),
    ({"lines": [line("4010", 10000, 0), line("2445", 0, 1), line("2443", 0, 9999)]}, {}),
    ({"lines": _purchase(10000, 8000, 2000, dimensions={"6": "P1"})}, {}),
    ({"lines": [line("4010", 10000, 0, dimensions={"6": "P1"}), line("2440", 0, 10000, dimensions={"6": "P1"})]}, {}),
  ]
  for days in ("2026-02-15", "2026-02-16", "2026-05-31", "2026-06-01"):
    variants.append(({"voucher": {**_VOUCHER, "entry_date": days}}, {}))
  for description in (None, "  ", "Inköp", "Faktura 17781", "Lev 412", " 77 81 "):
    variants.append(({"voucher": {**_VOUCHER, "description": description}}, {"arrival_number": 412}))
  # The moms as a share of the net, at and around each rate's half a percentage point.
  for percent in (25, 24.5, 24.51, 25.49, 25.5, 12, 11.5, 12.4, 6, 5.51, 6.5, 0, 18):
    vat = round(percent * 10, 2)
    total = round(1000 + vat, 2)
    variants.append(({"lines": _purchase(total, 1000, vat)}, {"total": total, "remaining_amount": total}))
  variants.append(({"lines": [line("2641", 500, 0), line("2440", 0, 500)]}, {"total": 500, "remaining_amount": 500}))
  return [[{**_BOOKS, **books}, {**_INPUT, **given}] for books, given in variants]


def input_cases() -> list[list[Any]]:
  valid = {k: v for k, v in _INPUT.items() if k not in ("mode", "remaining_amount")}
  overrides: list[dict[str, Any]] = [
    {},
    {"supplier_invoice_number": " 7781 ", "arrival_number": 412, "currency": " sek ", "payment_reference": " 4711 "},
    {"supplier_invoice_number": "  "},
    {"supplier_invoice_number": "7" * 101, "payment_reference": ""},
    {"supplier_id": "s", "journal_entry_id": 1},
    {"arrival_number": 0},
    {"arrival_number": 12.5},
    {"arrival_number": 2147483648},
    {"invoice_date": "2026-02-30"},
    {"invoice_date": "0026-03-02"},
    {"due_date": "2026-03-01"},
    {"total": 0},
    {"total": -100.005},
    {"total": 100.005},
    {"total": "100"},
    {"currency": "kr"},
    {"currency": "euro"},
    {"remaining_amount": 0},
    {"remaining_amount": 10000.01},
    {"remaining_amount": 5000},
    {"remaining_amount": 5000, "balance_as_of": "2026-03-01"},
    {"remaining_amount": 5000, "balance_as_of": "2099-01-01"},
    {"remaining_amount": 5000, "balance_as_of": "2026-03-31"},
    {"remaining_amount": 10000.01, "due_date": "2026-03-01", "balance_as_of": "2026-03-01"},
    {"items": []},
  ]
  return [[{**valid, **override}] for override in overrides]


def _record(export: str, all_cases: list[list[Any]], name: str) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": [{"args": args} for args in all_cases]}, f)
  command = ["node", str(HERE / "run.mjs"), "parity:purchasing_api10_oracle.ts", export, f.name, "--out", str(OUT / f"{name}.expected.json.gz")]
  subprocess.run(command, check=True)


def main() -> None:
  _record("voucherShape", shape_cases(), "register_booked_voucher_shape")
  _record("plan", plan_cases(), "register_booked_plan")
  _record("inputIssues", input_cases(), "register_booked_input")


if __name__ == "__main__":
  main()
