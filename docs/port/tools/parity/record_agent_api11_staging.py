"""Record the pure parts of staging from Accounted (agent.api.11 part 1, PLAN §6.2).

docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_agent_api11_staging.py   # writes tests/parity/agent/api11_staging_*.expected.json.gz"""

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/agent"

ID = "7c2b0000-0000-4000-8000-000000000001"
OTHER = "7c2b0000-0000-4000-8000-000000000002"

APPROVALS: list[list[Any]] = [
  *([type_, None] for type_ in ("open_collection_case", "create_grant", "confirm_supplier_payee", "create_voucher", "unheard_of", "collection_case_action")),
  *(["collection_case_action", {"action": action}] for action in ("start", "approve_step", "pause", "confirm_not_paid", "contest_dispute", "approve_legal_action", 1, None)),
  *([f"{verb}_recurring_schedule", {"auto_send": value}] for verb in ("create", "update") for value in (True, False, "true")),
  ["create_invoice", {"auto_send": True}],
]

ENTRY = {"journal_entry": {"total_debit": 1500.5}}
LINES = {"expected_lines": [{"debit": 100.004}, {"debit": "250,5"}, {"debit": "250.5"}, {"credit": 400}, None, {"debit": True}]}
PREVIEWS: list[list[Any]] = [
  *(["create_voucher", {"total_debit": value}] for value in (1000, 1000.01, "1500.5", " 1500 ", "", "x", None, True, {}, -2000, "0x7d0")),
  *([type_, {"total_debit": 5000}] for type_ in ("redate_entry", "bulk_book_invoices", "reconciliation_match", "unheard_of")),
  *([type_, ENTRY] for type_ in ("book_invoice", "book_supplier_invoice", "book_vat_settlement", "set_opening_balances_manual", "correct_opening_balances",
                                 "book_pos_sales_day", "book_webshop_order", "book_webshop_day")),
  ["book_invoice", {"journal_entry": None}],
  ["book_invoice", {"journal_entry": "x"}],
  ["send_invoice_peppol", {"invoice": {"total": 1250}}],
  *(["approve_supplier_invoice", preview] for preview in ({"total": 1200}, {"total_sek": 900, "total": 1200}, {"total_sek": None, "total": 1200})),
  ["categorize_transaction", {"amount": -1200}],
  ["create_supplier_invoice_from_inbox", {"total": 1200}],
  ["link_transaction_journal_entry", {"transaction_amount": -1200}],
  ["bulk_book_transactions", {"tx_sum": -1200}],
  ["link_supplier_invoice_voucher", {"payment_amount": 1200}],
  ["mark_invoice_paid", {"total": 1200}],
  ["create_supplier_payment_batch", {"total_amount": 1200}],
  ["create_expense_claim", {"amount_sek": 1200}],
  ["record_expense_payout", {"total_sek": 1200}],
  ["match_expense_payout", {"total_sek": 1200}],
  ["correct_entry_lines_inline", {"changed_amount_sek": 1200}],
  ["split_opening_balances_per_project", {"changed_amount_sek": 1200}],
  *(
    ["match_batch_allocate", preview]
    for preview in ({}, LINES, {"expected_lines": []}, {**LINES, "total_allocated": 900}, {"total_allocated": 900, "transaction_amount": -1100.5}, {"expected_lines": "x"})
  ),
  ["create_voucher", None],
  ["create_voucher", "x"],
]
CEILINGS: list[list[Any]] = [
  *(["api_key", 1000, type_, preview] for type_, preview in PREVIEWS),
  *([actor, limit, "create_voucher", {"total_debit": 1500}]
    for actor in ("api_key", "mcp_oauth", "service_account", "user", "cron", "agent_chat") for limit in (1500, 1499.99, 0, -1, None)),
]

INPUT = {"b": 1, "a": {"y": [1, 2.5, None], "x": "å"}}
TOKENS: list[list[Any]] = [
  ["suppliers.create", None, ID, INPUT, {"name": "Acme", "amount": 50.0}],
  ["suppliers.create", None, ID.upper(), {"a": {"x": "å", "y": [1, 2.5, None]}, "b": 1}, {"amount": 50, "name": "Acme"}],
  ["suppliers.create", None, OTHER, INPUT, {"name": "Acme", "amount": 50}],
  ["suppliers.archive", ["archived_at"], ID, INPUT, {"archived_at": "2026-10-15T09:12:00.000Z", "name": "Acme"}],
  ["suppliers.archive", ["archived_at"], ID, INPUT, {"name": "Acme"}],
  ["suppliers.archive", None, ID, {}, {}],
]
TOKEN_SHAPES: list[list[Any]] = [["pv1." + "A" * 43], ["pv1." + "A" * 42], ["pv1." + "A" * 44], ["pv1." + "=" * 43], ["pv2." + "A" * 43], [""]]

ROW = {
  "id": ID, "company_id": OTHER, "operation_type": "create_supplier", "title": "Skapa", "preview_data": {"name": "Acme"}, "status": "pending",
  "risk_level": "medium", "actor_type": "api_key", "actor_id": None, "actor_label": None, "rejection_category": None, "rejection_reason": None,
  "result_data": None, "created_at": "2026-10-15T09:12:00+00:00", "resolved_at": None,
}
VIEWS: list[list[Any]] = [
  *([{**ROW, "status": status}] for status in ("pending", "committing", "committed", "rejected", "failed_partial", "unknown", "new_status")),
  *([{**ROW, "status": "rejected", "rejection_category": category}] for category in ("failed", "expired", "superseded", "wrong_amount")),
  *(
    [{**ROW, "status": "rejected", "result_data": result}]
    for result in ({}, {"threw": True}, {"auto_rejected": True}, {"auto_rejected": True, "reason": "expired"}, {"error": "x"}, {"error": {}}, {"threw": "true"})
  ),
  [{**ROW, "status": "rejected", "rejection_category": "wrong_amount", "result_data": {"threw": True}}],
  *([{**ROW, "operation_number": number}] for number in (128, 0, -1, 1.5, "128", None)),
  [{**ROW, "preview_data": None, "agent_reason": "Därför", "batch_id": ID, "actor_id": OTHER, "actor_label": "Attestflöde"}],
]

DEEP: dict[str, Any] = {"ssn": "x"}
for _ in range(7):
  DEEP = {"a": DEEP}
PAYLOADS: list[list[Any]] = [
  [{}],
  *([{key: "19900101-1234"}] for key in ("personnummer", "pnr", "social_security_number", "ssn", "personal_number", "personnummer_encrypted", "personnummer_last4", "org_number")),
  [{"rows": [{"ok": 1}, {"employee": {"pnr": None}}]}],
  [DEEP],
  [DEEP["a"]["a"]],
]

CLAIM = {"operation_id": ID, "operation_type": "categorize_transaction", "status": "pending", "created_at": "2026-10-15T09:12:00+00:00", "transaction_ids": [OTHER]}
CLAIMS: list[list[Any]] = [[[CLAIM]], [[CLAIM, {**CLAIM, "operation_id": OTHER, "operation_type": "bulk_book_transactions", "status": "committing", "transaction_ids": [ID, OTHER]}]]]


def record(export: str, name: str, cases: list[list[Any]]) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json") as fixture:
    json.dump({"cases": [{"args": args} for args in cases]}, fixture)
    fixture.flush()
    out = OUT / f"api11_staging_{name}.expected.json.gz"
    command = ["node", str(HERE / "run.mjs"), "parity:agent_api11_staging_oracle.ts", export, fixture.name, "--conditions", "react-server", "--out", str(out)]
    subprocess.run(command, check=True)


record("tables", "tables", [[]])
record("approval", "approvals", APPROVALS)
record("ceiling", "ceilings", CEILINGS)
record("token", "tokens", TOKENS)
record("tokenShape", "token_shapes", TOKEN_SHAPES)
record("view", "views", VIEWS)
record("personnummer", "personnummer", PAYLOADS)
record("claimed", "claimed", CLAIMS)
