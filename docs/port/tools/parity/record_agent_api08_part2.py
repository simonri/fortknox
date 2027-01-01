"""Record the import, inbox and invoice booking operations from Accounted (agent.api.08 part 2, PLAN §6.2).

docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_agent_api08_part2.py     # writes tests/parity/agent/api08_part2_*.expected.json.gz"""

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/agent"

ID = "7c2b0000-0000-4000-8000-000000000001"
OTHER = "7c2b0000-0000-4000-8000-000000000002"
UNDO, REVIEW, DELETE, CONVERT = (
  "imports.sie.undo",
  "imports.opening-balance-review.acknowledge",
  "inbox-items.delete",
  "inbox-items.convert-to-supplier-invoice",
)
ON_ONE_ITEM = ("get", "delete", "restore", "unmatch-transaction")
IDS = [
  *(f"imports.{name}" for name in ("bank.undo", "sie.undo", "sie.resume", "opening-balance-review.acknowledge")),
  *(
    f"inbox-items.{verb}"
    for verb in ("list", "list-removed", "update-extracted-data", "convert-to-supplier-invoice", "match-supplier", "match-transaction", *ON_ONE_ITEM)
  ),
  "invoices.book",
  "invoices.bulk-book",
  "supplier-invoices.book",
]

SIE = {
  "import_id": ID,
  "filename": "bokslut-2025.se",
  "fiscal_year_start": "2025-01-01",
  "fiscal_year_end": "2025-12-31",
  "current_state": "completed",
  "would_change": True,
  "posted_entries_to_reverse": 212,
}
DIFFERS = [
  {"account_number": "1930", "account_name": "Företagskonto", "previous_ub_net": 10500, "current_ib_net": 10000, "difference": 500},
  {"account_number": "2099", "account_name": "Årets resultat", "previous_ub_net": -11734.5, "current_ib_net": -10000, "difference": -1734.5},
]
YEAR = {
  "fiscal_period_id": ID,
  "period_name": "Räkenskapsår 2026",
  "review_token": OTHER,
  "opening_balance_entry_id": ID,
  "previous_period_name": "Räkenskapsår 2025",
  "ib_matches_previous_ub": True,
  "checked_accounts": 19,
  "discrepancies": [],
}
INVOICE = {"supplier_invoice_number": " 55012 ", "supplier_name": "Leverantören AB", "total": 6250, "currency": "SEK"}
TITLES: list[list[Any]] = [
  ["imports.bank.undo", {"transaction_id": ID}, {"bank_file_import_id": OTHER}],
  *([UNDO, {"import_id": ID}, preview] for preview in (SIE, {**SIE, "filename": None}, {})),
  [UNDO, {"import_id": ID}],
  *([REVIEW, {"fiscal_period_id": ID}, preview] for preview in (YEAR, {}, {"period_name": None})),
  [REVIEW, {"fiscal_period_id": ID}],
  *(
    [DELETE, {"inbox_item_id": ID}, preview]
    for preview in (
      {"supplier_name": " Hosting Inc. ", "file_name": "faktura-42.pdf", "email_subject": "Ditt kvitto"},
      {"email_subject": "Ditt kvitto", "file_name": " "},
      {"supplier_name": "Hosting Inc.", "file_name": 42},
      {"file_name": "x" * 400},
      {},
    )
  ),
  [DELETE, {"inbox_item_id": ID}],
  ["inbox-items.unmatch-transaction", {"inbox_item_id": ID}],
  ["invoices.book", {"invoice_id": ID}],
  *(["invoices.bulk-book", {"invoice_ids": ids}] for ids in ([ID], [ID, ID], [ID, OTHER, ID], [], ID)),
  *(
    ["supplier-invoices.book", {"supplier_invoice_id": ID}, preview]
    for preview in (
      INVOICE,
      {**INVOICE, "total": 380.5, "currency": "EUR"},
      {**INVOICE, "total": 1234567.891, "currency": " "},
      {"supplier_name": "Leverantören AB", "total": "x"},
      {"supplier_invoice_number": 55012, "total": -100},
      {"total": 0},
      {"supplier_invoice_number": "55012"},
      {},
    )
  ),
  ["supplier-invoices.book", {"supplier_invoice_id": ID}],
]
STAGED: list[list[Any]] = [
  ["imports.bank.undo", {"transaction_id": ID}, {"bank_file_import_id": OTHER, "would_delete_transactions": 3}],
  ["imports.bank.undo", {"bank_file_import_id": ID}, {}],
  [UNDO, {"import_id": ID, "reason": "Fel år"}, SIE],
  [UNDO, {"import_id": ID}, {**SIE, "would_change": False, "current_state": "undone", "fiscal_year_end": None}],
  [REVIEW, {"fiscal_period_id": ID}, YEAR],
  [REVIEW, {"fiscal_period_id": ID}, {**YEAR, "opening_balance_entry_id": None, "previous_period_name": None}],
  [REVIEW, {"fiscal_period_id": ID}, {**YEAR, "ib_matches_previous_ub": False, "discrepancies": DIFFERS}],
  ["supplier-invoices.book", {"supplier_invoice_id": ID}, INVOICE],
]

FIELDS: list[dict[str, Any]] = [
  {},
  {"documentKind": "receipt"},
  {"documentKind": None},
  {"documentKind": "x"},
  {"supplier": {"name": " Clas Ohlson AB ", "orgNumber": None}},
  {"supplier": None},
  {"invoice": {"invoiceDate": "2026-02-30", "currency": "sek"}},
  {"invoice": {"invoiceDate": "2026-09-01", "dueDate": "2026-13-01"}},
  {"totals": {"total": 499.5, "subtotal": None}},
  {"totals": {"total": "499"}},
  {"lineItems": []},
  {"unknown": 1, "totals": {}},
]
ITEM = {"description": "Kontorsmaterial", "amount": 399.2, "account_number": "6110", "vat_rate": 0.25}
BILL = {"inbox_item_id": ID, "supplier_id": OTHER, "supplier_invoice_number": "F-2026-118", "invoice_date": "2026-09-01", "items": [ITEM]}
BILLS: list[dict[str, Any]] = [
  {},
  {"due_date": "2026-09-30", "delivery_date": "", "currency": "EUR", "exchange_rate": 11.25, "payment_reference": "123", "notes": "n"},
  {
    "delivery_date": "2026-09-01",
    "vat_treatment": "standard_25",
    "default_dimensions": {"1": "KS01"},
    "vat_breakdown": [{"vat_rate": 0.25, "vat_amount": 99.8}],
  },
  {"reverse_charge": True, "reverse_charge_kind": "eu_goods", "vat_treatment": "reverse_charge"},
  {"reverse_charge_kind": "goods", "vat_treatment": "x", "currency": "XXX", "exchange_rate": 0},
  {"supplier_invoice_number": " "},
  {"supplier_invoice_number": ""},
  {"supplier_id": "x", "invoice_date": "2026-9-1"},
  {"ore_rounding": True, "paid_with_private_funds": True},
  {"items": []},
  {"items": [{**ITEM, "quantity": 2, "unit": "st", "unit_price": 10.5, "vat_amount": 5, "vat_code": "25", "apply_slp": False, "dimensions": {"6": "P001"}}]},
  {"items": [{**ITEM, "accrual_period_start": "2026-09-01", "accrual_period_end": None, "accrual_balance_account": "1710", "reverse_charge_rate": 0.25}]},
  # The conversion checks the cross-field rules itself: the input lets them through.
  {"items": [{**ITEM, "vat_amount": 500, "accrual_period_end": "2026-09-30"}]},
  {"items": [{**ITEM, "accrual_balance_account": "6110", "reverse_charge_rate": 0.2, "vat_rate": 0.5}]},
  {"items": [{**ITEM, "account_number": 6110}, {"description": "", "account_number": "61"}]},
  {"items": [{**ITEM, "private": True}], "unknown": 1},
]
PARSED: list[list[Any]] = [
  *([op, {}] for op in IDS),
  *(
    ["imports.bank.undo", body]
    for body in (
      {"bank_file_import_id": ID},
      {"transaction_id": ID},
      {"bank_file_import_id": ID, "transaction_id": OTHER},
      {"transaction_id": "nope"},
      {"bank_file_import_id": None},
    )
  ),
  *([UNDO, {"import_id": ID, **body}] for body in ({}, {"reason": ""}, {"reason": "x" * 500}, {"reason": "x" * 501}, {"reason": None}, {"import_id": "x"})),
  *(["imports.sie.resume", {"import_id": value}] for value in (ID, "x")),
  *(
    [REVIEW, {"fiscal_period_id": ID, **body}]
    for body in (
      {},
      {"review_token": OTHER, "opening_balance_entry_id": None},
      {"opening_balance_entry_id": ID},
      {"review_token": None},
      {"review_token": "abc", "opening_balance_entry_id": "x"},
      {"fiscal_period_id": "Räkenskapsår 2026"},
    )
  ),
  *(
    ["inbox-items.list", body]
    for body in (
      {"status": "error", "unprocessed_only": "true", "cursor": "", "limit": "100"},
      {"status": "processing"},
      {"unprocessed_only": True},
      *({"limit": limit} for limit in (0, 1, 101, 1.5, "abc", "")),
    )
  ),
  ["inbox-items.get", {"inbox_item_id": ID, "include": "reading"}],
  ["inbox-items.get", {"inbox_item_id": ID, "include": "text"}],
  *([f"inbox-items.{verb}", {"inbox_item_id": item}] for verb in ON_ONE_ITEM for item in (ID, "x")),
  *(["inbox-items.update-extracted-data", {"inbox_item_id": ID, **body}] for body in FIELDS),
  ["inbox-items.update-extracted-data", {"inbox_item_id": "x", "totals": {"total": 1}}],
  *([CONVERT, {**BILL, **body}] for body in BILLS),
  *(["inbox-items.match-supplier", {"inbox_item_id": ID, "supplier_id": value}] for value in (OTHER, "x")),
  *(
    ["inbox-items.match-transaction", {"inbox_item_id": ID, "transaction_id": OTHER, **body}]
    for body in ({}, {"mismatch_reason": " delbetalning "}, {"mismatch_reason": "x" * 301}, {"mismatch_reason": None}, {"transaction_id": "x"})
  ),
  *(["invoices.book", {"invoice_id": value}] for value in (ID, "x")),
  *(["supplier-invoices.book", {"supplier_invoice_id": value}] for value in (ID, "x")),
  *(["invoices.bulk-book", {"invoice_ids": value}] for value in ([ID, ID], [], ["x"], [ID] * 200, [ID] * 201, ID)),
]


def record(export: str, name: str, cases: list[list[Any]]) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json") as fixture:
    json.dump({"cases": [{"args": args} for args in cases]}, fixture)
    fixture.flush()
    out = OUT / f"api08_part2_{name}.expected.json.gz"
    # react-server: the services the operations import are server-only.
    command = ["node", str(HERE / "run.mjs"), "parity:agent_api08_part2_oracle.ts", export, fixture.name, "--conditions", "react-server", "--out", str(out)]
    subprocess.run(command, check=True)


record("ids", "ids", [[]])
record("shape", "shapes", [[op] for op in IDS])
record("inputOutline", "input_fields", [[op] for op in IDS])
record("outputOutline", "output_fields", [[op] for op in IDS])
record("title", "titles", TITLES)
record("staged", "staged", STAGED)
record("parse", "inputs", PARSED)
