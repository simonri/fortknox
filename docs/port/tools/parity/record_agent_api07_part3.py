"""Record the document and expense claim operations from Accounted (agent.api.07 part 3, PLAN §6.2).

docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_agent_api07_part3.py     # writes tests/parity/agent/api07_part3_*.expected.json.gz"""

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/agent"

ID = "7c2b0000-0000-4000-8000-000000000001"
OTHER = "5b1c0000-0000-4000-8000-000000000002"
DOCUMENTS = ("documents.list", "documents.get", "documents.delete", "documents.set-type", "transactions.attach-document", "transactions.detach-document")
CLAIMS = ("list", "get", "create", "delete", "record-payout")
IDS = [*DOCUMENTS, *(f"expense-claims.{verb}" for verb in CLAIMS), "transactions.match-expense-payout"]

PREVIEW: dict[str, Any] = {
  "transaction_id": ID,
  "transaction_description": "CLAS OHLSON",
  "transaction_amount": -500,
  "transaction_currency": "SEK",
  "transaction_date": "2026-09-01",
  "document_id": OTHER,
  "document_file_name": "kvitto.pdf",
  "document_mime_type": "application/pdf",
  "document_vendor_name": "Clas Ohlson",
  "document_amount": 500,
  "document_currency": "SEK",
  "document_invoice_date": "2026-09-01",
  "replaces_document": False,
  "previous_document_id": None,
  "previous_document_file_name": None,
}
PIN = {"previous_document_id": ID, "previous_document_file_name": "gammalt.pdf"}
STAGED: list[list[Any]] = [
  [{"transaction_id": ID, "document_id": OTHER}, {**PREVIEW, **changes}]
  for changes in (
    {},
    {"mismatch_reason": "Delbetalning"},
    {"mismatch_reason": ""},
    {"moves_from_transaction_ids": []},
    {"moves_from_transaction_ids": [OTHER]},
    PIN,
    {**PIN, "replaces_document": True},
    {**PIN, "replaces_document": True, "previous_document_stays": True},
    {**PIN, "adds_to_verifikat": True},
    {"transaction_date": None},
    {"shared_document_warning": "Dokumentet är redan föreslaget."},
    {"shared_document_warning": None},
  )
]
TITLES: list[list[Any]] = [
  ["documents.delete", {}],
  *(["documents.set-type", {}, preview] for preview in ({"file_name": "stamma.pdf", "new_type": "Stämmoprotokoll"}, {"file_name": None}, {})),
  ["documents.set-type", {}],
  *(
    ["transactions.attach-document", {"transaction_id": ID}, preview]
    for preview in (PREVIEW, {**PREVIEW, "transaction_description": ""}, {**PREVIEW, "transaction_description": None, "document_file_name": None}, {})
  ),
  ["transactions.attach-document", {"transaction_id": ID}],
  ["transactions.detach-document", {}],
  ["expense-claims.create", {"description": "USB-hubb"}],
  ["expense-claims.delete", {}],
  *(["expense-claims.record-payout", body] for body in ({"claim_ids": [ID]}, {"claim_ids": [ID, OTHER]}, {"claim_ids": "x"}, {})),
  ["transactions.match-expense-payout", {}],
]
THROWN: list[list[Any]] = [
  [{"code": "PERIOD_LOCKED"}],
  [{"code": "PERIOD_LOCKED", "messageSv": "Året är låst.", "details": {"date": "2026-01-31"}}],
  [{"code": "PERIOD_LOCKED", "messageSv": "Året är låst.", "remediation": {"description": "Use the open year."}}],
  [{"code": "DOC_NOT_FOUND", "messageSv": ""}],
  [{"code": "NO_SUCH_CODE"}],
]

LIST: list[dict[str, Any]] = [
  *({"doc_type": kind} for kind in ("receipt", "agreements", "other", "untyped", "minutes.board", "booked", "nope", "", None)),
  *({"linked": linked} for linked in ("true", "false", "yes", True)),
  {"journal_entry_id": "x"},
  {"journal_entry_id": ID, "uploaded_from": "2026-01-01", "uploaded_to": "2026-12-31", "current_only": "false", "cursor": "abc", "limit": "20"},
  {"uploaded_from": "2026-1-1", "uploaded_to": "20261231"},
  {"uploaded_from": "2026-13-45"},
  {"uploaded_from": "2026-01-01\n"},
  {"current_only": "1"},
  *({"limit": limit} for limit in (0, 1, 100, 101, 1.5, "abc", "", None, True)),
  {"unknown": 1},
]
GET: list[dict[str, Any]] = [
  *({"include": parts} for parts in ("text", "text,reading,links,arrivals", "text, links", "text,", "", "pages", "text,text", "text\n", None, ["text"])),
  *({"from_page": page} for page in (0, "1", 1.5, "x")),
  *({"max_chars": chars} for chars in (199, 200, "100000", 100001, "")),
]
CLAIM: dict[str, Any] = {
  "description": " USB-hubb ",
  "expense_date": "2026-09-01",
  "amount": 500,
  "vat_amount": 100,
  "expense_account": "5410",
  "claimant_name": "Anna Svensson",
}
LINES = [
  {"account_number": "5410", "debit_amount": 400, "dimensions": {"6": "P001"}},
  {"account_number": "2641", "debit_amount": 100},
  {"account_number": "2893", "credit_amount": 500, "line_description": None},
]
CREATE: list[dict[str, Any]] = [
  CLAIM,
  *({**CLAIM, "vat_amount": vat} for vat in (0, 500, -1, 99.995)),
  *({**CLAIM, "amount": amount} for amount in (0, "500", 1e15)),
  *({**CLAIM, "expense_account": account} for account in ("1930", "541", 5410)),
  {**CLAIM, "employee_id": None, "document_id": None, "inbox_item_id": None},
  {**CLAIM, "employee_id": ID, "claimant_name": " "},
  {**CLAIM, "claimant_name": " "},
  {**CLAIM, "currency": "EUR", "exchange_rate": 11.25},
  {**CLAIM, "currency": "XXX", "exchange_rate": 0},
  {**CLAIM, "reverse_charge": "eu_services"},
  {**CLAIM, "vat_amount": 0, "reverse_charge": "eu_services"},
  {**CLAIM, "vat_amount": 0, "reverse_charge": "eu_services", "lines": LINES},
  {**CLAIM, "lines": LINES, "dimensions": {"1": "KS01"}},
  {**CLAIM, "lines": LINES[:1]},
  {**CLAIM, "lines": [{**LINES[0], "credit_amount": 1}, LINES[2]]},
  {**CLAIM, "expense_date": "2026-02-30"},
  {**CLAIM, "unknown": 1},
]
PAYOUT: dict[str, Any] = {"claim_ids": [ID], "payout_date": "2026-09-05", "cash_account": "1930"}
ATTACH = {"transaction_id": ID, "document_id": OTHER}
PARSED: list[list[Any]] = [
  *([op, {}] for op in IDS),
  *(["documents.list", body] for body in LIST),
  *(["documents.get", {"document_id": ID, **body}] for body in ({}, *GET)),
  *([op, {"document_id": document}] for op in ("documents.get", "documents.delete") for document in (ID, "x", None)),
  *(["documents.set-type", {"document_id": ID, "doc_type": kind}] for kind in ("minutes.board", "agreement.loan", "untyped", "agreements", None)),
  *(["transactions.attach-document", {**ATTACH, **body}] for body in ({}, {"document_id": "x"}, {"unknown": 1})),
  *(["transactions.attach-document", {**ATTACH, "mismatch_reason": reason}] for reason in ("  Delbetalning ", "", "  ", "x" * 300, "x" * 301, " " + "x" * 300, None, 7)),
  *(["transactions.detach-document", {"transaction_id": tx}] for tx in (ID, "x")),
  *(["expense-claims.list", {"status": status}] for status in ("registered", "paid", "open", None)),
  *(["expense-claims.list", body] for body in ({"employee_id": ID, "cursor": "abc", "limit": "100"}, {"employee_id": "x"}, {"limit": 101})),
  *([op, {"expense_claim_id": claim}] for op in ("expense-claims.get", "expense-claims.delete") for claim in (ID, "x")),
  *(["expense-claims.create", body] for body in CREATE),
  *(["expense-claims.record-payout", {**PAYOUT, **body}] for body in ({}, {"notes": " x "}, {"claim_ids": []}, {"claim_ids": [ID] * 201}, {"cash_account": "2893"}, {"cash_account": 1930}, {"payout_date": "x"})),
  *(["transactions.match-expense-payout", body] for body in ({"transaction_id": ID, "claim_ids": [OTHER]}, {"claim_ids": [OTHER]}, {"transaction_id": "x", "claim_ids": []})),
]


def record(export: str, name: str, cases: list[list[Any]]) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json") as fixture:
    json.dump({"cases": [{"args": args} for args in cases]}, fixture)
    fixture.flush()
    out = OUT / f"api07_part3_{name}.expected.json.gz"
    # react-server: the services the operations import are server-only.
    command = ["node", str(HERE / "run.mjs"), "parity:agent_api07_part3_oracle.ts", export, fixture.name, "--conditions", "react-server", "--out", str(out)]
    subprocess.run(command, check=True)


record("ids", "ids", [[]])
record("shape", "shapes", [[op] for op in IDS])
record("inputOutline", "input_fields", [[op] for op in IDS])
record("outputOutline", "output_fields", [[op] for op in IDS])
record("title", "titles", TITLES)
record("stagedAttach", "staged_attach", STAGED)
record("thrown", "thrown", THROWN)
record("parse", "inputs", PARSED)
