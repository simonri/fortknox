"""Record the bank transaction operations from Accounted (agent.api.11 part 1, PLAN §6.2).

docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_agent_api11_part1.py     # writes tests/parity/agent/api11_part1_*.expected.json.gz"""

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/agent"

ID = "7c2b0000-0000-4000-8000-000000000001"
OTHER = "7c2b0000-0000-4000-8000-000000000002"
THIRD = "7c2b0000-0000-4000-8000-000000000003"
DELETE, UPDATE, RATE, LINK, MATCH, BULK = IDS = [
  f"transactions.{verb}" for verb in ("delete", "update", "refresh-exchange-rate", "link-journal-entry", "match-batch", "bulk-book")
]
ROW = {"transaction_id": ID}
PAIR = {**ROW, "journal_entry_id": OTHER}
SETTLED = {**PAIR, "invoice_id": THIRD}

CUSTOMER = {"kind": "customer_invoice", "invoice_id": OTHER, "amount": 500}
SUPPLIER = {"kind": "supplier_invoice", "supplier_invoice_id": OTHER, "amount": 750.5}
BATCH = {**ROW, "allocations": [CUSTOMER]}
PAID = {**ROW, "allocations": [SUPPLIER]}
FEE = {"account": "6570", "amount": 12.5}
DEBT = {"account": "2440", "amount": 900}
RECEIVABLE = {"account": "1510", "amount": 900}

LINE = {"account_number": "1930", "debit_amount": 100, "credit_amount": 0, "currency": "SEK"}
SALE = {"account_number": "3001", "debit_amount": 0, "credit_amount": 100, "currency": "SEK"}
ROWS = {"tx_ids": [ID, OTHER]}
TO_VOUCHER = {**ROWS, "existing_journal_entry_id": THIRD}
MANUAL = {**ROWS, "entry_description": "Swish", "manual_lines": [LINE, SALE]}
TEMPLATE = {**ROWS, "template_id": THIRD, "mode": "sum_per_account", "entry_description": "Swish"}

ENTRY = {"entry_date": "2026-09-20", "lines": []}
BANK_ROW = {"transaction_description": "BG 5050-1055", "transaction_amount": -1000.5, "transaction_currency": "SEK", "transaction_date": "2026-05-12"}
LINKED = {**BANK_ROW, "voucher_label": "A-12", "voucher_date": "2026-05-10", "invoice_id": None, "invoice_number": None, "invoice_status": None, "remaining_amount": None}
WARNING = {"code": "SI_SIGNED_BANK_PAYMENT", "message_sv": "Banken betalar ändå.", "message_en": "The bank pays anyway."}
ALLOCATED = {
  **BANK_ROW,
  "allocations_count": 2,
  "allocations_kind": "supplier_invoice",
  "total_allocated": 1000.5,
  "expected_entry_date": "2026-05-12",
  "expected_description": "Samlad betalning",
  "expected_lines": [{"account": "2440", "debit": 1000.5}],
  "expected_lines_balanced": True,
  "expected_fx": None,
}
BOOKED = {
  "mode": "create_new",
  "tx_count": 2,
  "tx_date": "2026-05-12",
  "direction": "income",
  "lead_description": "Swish",
  "tx_sum": 1250.5,
  "tx_sum_abs": 1250.5,
  "currency": "SEK",
  "entry_description": "Swish",
  "lines": [{**LINE, "account_name": "Företagskonto", "line_description": "Swish", "dimensions": {"1": "NORR"}}, {**SALE, "dimensions": {}, "line_description": None}],
}

LINK_PREVIEWS: list[dict[str, Any]] = [
  {},
  LINKED,
  {**LINKED, "transaction_description": None},
  {**LINKED, "transaction_description": "", "voucher_date": "2026-06-01"},
  {**LINKED, "invoice_id": THIRD, "invoice_number": "F-9", "invoice_status": "paid", "remaining_amount": 0},
  {**LINKED, "invoice_id": THIRD, "invoice_number": None, "invoice_status": "partially_paid", "remaining_amount": 12.5, "sale_entry": ENTRY},
]
MATCH_PREVIEWS: list[dict[str, Any]] = [
  {},
  ALLOCATED,
  {**ALLOCATED, "allocations_kind": "customer_invoice", "total_fees": 12.5, "total_debts": 900, "transaction_description": ""},
  {**ALLOCATED, "total_fees": 0, "total_debts": 0, "already_explained_by": "A57 + A58", "duplicate_check_failed": True},
  {**ALLOCATED, "duplicate_check_failed": True, "warnings": [WARNING, None, {"code": "x"}, {"message_sv": ""}, "x"]},
  {**ALLOCATED, "warnings": "x"},
  {**ALLOCATED, "registration_entries": [{"supplier_invoice_id": ID, "journal_entry": ENTRY}], "sale_entries": [{"invoice_id": ID, "journal_entry": ENTRY}]},
]
BULK_PREVIEWS: list[dict[str, Any]] = [
  {},
  BOOKED,
  {**BOOKED, "direction": "expense", "tx_sum": -1234567.895, "tx_date_to": "2026-05-31", "existing_entry_date": "2026-06-02"},
  {**BOOKED, "lines": None, "tx_date_to": "2026-05-31", "existing_entry_date": "2026-05-02"},
  {**BOOKED, "entry_description": None, "dimension_resolutions": [{"input": "Norr", "code": "NORR"}], "will_activate_accounts": ["3001"]},
]
STAGED: list[list[Any]] = [
  *([LINK, input_, preview] for input_ in (PAIR, SETTLED) for preview in LINK_PREVIEWS),
  *([MATCH, input_, preview] for input_ in (BATCH, PAID) for preview in MATCH_PREVIEWS),
  *(
    [BULK, input_, preview]
    for input_ in (TO_VOUCHER, MANUAL, {**MANUAL, "default_dimensions": {"1": "Norr"}}, TEMPLATE, {**TEMPLATE, "default_dimensions": {"1": "Norr", "6": "P1"}})
    for preview in BULK_PREVIEWS
  ),
]
TITLES: list[list[Any]] = [
  *([LINK, input_] for input_ in (PAIR, SETTLED)),
  *([LINK, input_, preview] for input_ in (PAIR, SETTLED) for preview in LINK_PREVIEWS),
  *([MATCH, {**ROW, "allocations": [CUSTOMER] * count}] for count in (0, 1, 2)),
  *([MATCH, {**ROW, "allocations": [CUSTOMER] * count}, preview] for count in (1, 3) for preview in MATCH_PREVIEWS[:3]),
  *([BULK, input_] for input_ in (TO_VOUCHER, MANUAL)),
  *([BULK, input_, preview] for input_ in (TO_VOUCHER, MANUAL, {**TO_VOUCHER, "tx_ids": [ID]}) for preview in BULK_PREVIEWS),
]
UPGRADED: list[list[Any]] = [
  *([LINK, params] for params in (PAIR, SETTLED, {**PAIR, "invoice_id": None})),
  *(
    [BULK, params]
    for params in (
      MANUAL,
      {**ROWS, "new_entry": {"description": "Swish", "lines": [LINE, SALE]}, "allow_duplicate": False, "existing_journal_entry_id": None},
      {**ROWS, "new_entry": {"description": "Swish", "lines": [LINE, SALE]}, "allow_duplicate": True},
      {**ROWS, "new_entry": None, "existing_journal_entry_id": THIRD},
      {**ROWS, "allow_duplicate": True, "existing_journal_entry_id": THIRD},
      {**ROWS, "allow_duplicate": "true", "new_entry": {}},
    )
  ),
]

VOUCHERS = [
  {"journal_entry_id": OTHER, "voucher_label": "A57", "entry_date": "2026-07-31", "amount": 1000},
  {"journal_entry_id": THIRD, "voucher_label": "A58", "entry_date": "2026-08-02", "amount": 250},
]
CASH_ACCOUNT = "7c2b0000-0000-4000-8000-000000000009"


def explained(count: int, *, forced: bool, cash_account: str | None = CASH_ACCOUNT) -> dict[str, Any]:
  details = {"vouchers": VOUCHERS[:count], "total": 88250, "bank_account_number": "1930", "same_date": False, "force_rejected": forced}
  return {"code": "BATCH_TX_POSSIBLE_DUPLICATE", "details": {**details, "transaction_id": ID, "cash_account_id": cash_account}}


COVERED = {"settlement_account": "1930", "covered_through": "2026-04-30", "transaction_ids": [ID, OTHER]}
BY_VOUCHER = {**COVERED, "covered_by": "manual_voucher", "covering_voucher": {"voucher_label": "A7", "entry_date": "2026-04-30"}}
CANDIDATE = {"voucher_label": "A12", "entry_date": "2026-05-12", "amount_verified": True}
REFUSALS: list[list[Any]] = [
  *(
    [MATCH, explained(count, forced=forced), *scopes]
    for count in (1, 2)
    for forced in (False, True)
    for scopes in ([], [["transactions:write"]], [["transactions:write", "reconciliation:write"]], [[]])
  ),
  [MATCH, explained(1, forced=False, cash_account=None)],
  [MATCH, {"code": "BATCH_TX_POSSIBLE_DUPLICATE"}],
  [MATCH, {"code": "BATCH_FOREIGN_CURRENCY", "details": {"currency": "EUR"}}],
  *(
    [MATCH, {"code": "BATCH_CASH_METHOD_UNBOOKED_INVOICE", "details": {"invoices": invoices}}]
    for invoices in (
      [{"id": ID, "invoice_number": "F-1"}, {"id": OTHER, "invoice_number": None}],
      [{"id": ID, "kind": "supplier_invoice", "invoice_number": "55"}],
      [],
    )
  ),
  [MATCH, {"code": "BATCH_CASH_METHOD_UNBOOKED_INVOICE"}],
  [MATCH, {"code": "BATCH_TX_NOT_FOUND"}],
  *([BULK, {"code": "BULK_BOOK_TXS_NOT_FOUND", "details": details}] for details in ({"missing_tx_ids": [ID, OTHER]}, {"missing_tx_ids": []}, {"expected": 2})),
  *([BULK, {"code": code}] for code in (
    "BULK_BOOK_TXS_NOT_FOUND",
    "BULK_BOOK_DATE_MISMATCH",
    "BULK_BOOK_DIRECTION_MISMATCH",
    "BULK_BOOK_MIXED_CURRENCY",
    "TRANSACTION_BOOK_POSSIBLE_DUPLICATE",
    "BULK_BOOK_AMOUNT_MISMATCH",
    "BULK_BOOK_INVALID_ACCOUNT",
    "BULK_BOOK_LEDGER_DAY_COVERED",
    "BULK_BOOK_PERIOD_LOCKED",
  )),
  *(
    [BULK, {"code": "TRANSACTION_BOOK_POSSIBLE_DUPLICATE", "details": {"transaction_id": ID, "candidate": candidate}}]
    for candidate in (
      CANDIDATE,
      {**CANDIDATE, "amount_verified": False},
      {**CANDIDATE, "account_number": "1930", "covering": {"unlinked": 1250.5}},
      {**CANDIDATE, "account_number": None, "covering": {"unlinked": 100}},
      None,
    )
  ),
  *(
    [BULK, {"code": "BULK_BOOK_AMOUNT_MISMATCH", "details": details}]
    for details in (
      {"tx_sum": 100, "lines_bank_net": 90.5},
      {"tx_sum": 100, "lines_bank_net": 90.5, "bank_accounts": ["1930", "1940"]},
      {"tx_sum": 100, "lines_bank_net": 90.5, "bank_accounts": ["1930"], "account": "1930", "account_tx_sum": -80.25, "account_net": 0},
      {"bank_accounts": ["1930"], "transfer_accounts": ["1940", "1950"]},
      {"bank_accounts": ["1930"], "transfer_accounts": ["1940"], "link_existing": True},
    )
  ),
  *(
    [BULK, {"code": "BULK_BOOK_INVALID_ACCOUNT", "details": details}]
    for details in ({"inactive_accounts": ["3001"], "not_in_chart": ["3999"]}, {"not_in_chart": ["3999"]}, {"inactive_accounts": []}, {})
  ),
  *(
    [BULK, {"code": "BULK_BOOK_LEDGER_DAY_COVERED", "details": details}]
    for details in (
      {"coverage": [BY_VOUCHER], "uncovered_transaction_ids": [THIRD]},
      {"coverage": [{**COVERED, "covered_by": "manual_voucher"}, {**COVERED, "settlement_account": "1940", "covered_by": "sie_import"}]},
      {"coverage": []},
    )
  ),
]

PARSED: list[list[Any]] = [
  *([op, body] for op in IDS for body in ({}, ROW, {**ROW, "unknown": 1}, {"transaction_id": "x"}, {"transaction_id": None}, {"transaction_id": ID.upper()})),
  *([UPDATE, {**ROW, "description": value}] for value in (" Lunch ", "", "  ", "x" * 500, "x" * 501, None, 1)),
  *([UPDATE, {**ROW, "account_number": value}] for value in ("1931", "1910", "2890", "2899", "3001", "193", 1931, "", None)),
  [UPDATE, {"transaction_id": "x", "description": "Lunch", "account_number": "1"}],
  *([LINK, body] for body in (PAIR, SETTLED, {**PAIR, "invoice_id": None}, {**PAIR, "journal_entry_id": "x"}, {"journal_entry_id": "x", "transaction_id": "y"})),
  *(
    [MATCH, {**ROW, "allocations": allocations}]
    for allocations in (
      [CUSTOMER],
      [SUPPLIER],
      [CUSTOMER, SUPPLIER],
      [],
      [CUSTOMER] * 501,
      None,
      [None],
      [{}],
      [{"kind": "x"}],
      [{"kind": "customer_invoice", "amount": 1}],
      [{**CUSTOMER, "amount": 0}],
      [{**CUSTOMER, "amount": -1}, SUPPLIER],
      [{**CUSTOMER, "amount": "1"}],
      [{**CUSTOMER, "invoice_id": "x"}],
    )
  ),
  *(
    [MATCH, {**base, **more}]
    for base in (BATCH, PAID, {**PAID, "transaction_id": "x"})
    for more in (
      {"force": True},
      {"force": True, "expected_journal_entry_ids": [THIRD]},
      {"force": False, "expected_journal_entry_ids": []},
      {"expected_journal_entry_ids": [THIRD] * 11, "force": "true"},
      {"fees": [FEE]},
      {"fees": []},
      {"fees": [{**FEE, "account": "1930"}]},
      {"fees": [{**FEE, "amount": 0}]},
      {"fees": [{**FEE, "amount": 5000}]},
      {"fees": [{**FEE, "description": "x" * 400}]},
      {"fees": [FEE] * 6},
      {"supplier_debts": [DEBT]},
      {"supplier_debts": [{**DEBT, "account": "1510"}]},
      {"customer_receivables": [RECEIVABLE]},
      {"customer_receivables": [{**RECEIVABLE, "account": "2440", "amount": -1}]},
      {"fees": [FEE] * 3, "supplier_debts": [DEBT] * 3, "customer_receivables": [RECEIVABLE] * 3},
    )
  ),
  *(
    [BULK, body]
    for body in (
      ROWS,
      TO_VOUCHER,
      MANUAL,
      TEMPLATE,
      {"tx_ids": []},
      {"tx_ids": [ID] * 201, "existing_journal_entry_id": THIRD},
      {**TO_VOUCHER, **MANUAL},
      {**TO_VOUCHER, "default_dimensions": {"1": "NORR"}},
      {**TO_VOUCHER, "force": True},
      {**ROWS, "template_id": THIRD},
      {**MANUAL, "entry_description": ""},
      {**MANUAL, "manual_lines": [LINE]},
      {**MANUAL, "default_dimensions": {"1": "NORR", "6": "P1"}},
      {**MANUAL, "manual_lines": [{**LINE, "dimensions": {"1": "NORR"}, "line_description": "Swish"}, {**SALE, "account_number": 3001}]},
    )
  ),
]


def record(export: str, name: str, cases: list[list[Any]]) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json") as fixture:
    json.dump({"cases": [{"args": args} for args in cases]}, fixture)
    fixture.flush()
    out = OUT / f"api11_part1_{name}.expected.json.gz"
    # react-server: the services the operations import are server-only.
    command = ["node", str(HERE / "run.mjs"), "parity:agent_api11_part1_oracle.ts", export, fixture.name, "--conditions", "react-server", "--out", str(out)]
    subprocess.run(command, check=True)


record("ids", "ids", [[]])
record("shape", "shapes", [[op] for op in IDS])
record("inputOutline", "input_fields", [[op] for op in IDS])
record("outputOutline", "output_fields", [[op] for op in IDS])
record("title", "titles", TITLES)
record("staged", "staged", STAGED)
record("upgraded", "upgraded", UPGRADED)
record("refusal", "refusals", REFUSALS)
record("parse", "inputs", PARSED)
print(len(PARSED), "inputs")
