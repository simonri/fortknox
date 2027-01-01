"""Record the VAT filing record and momsredovisning operations and the staged create_invoice from Accounted (agent.api.11 part 2, PLAN §6.2).

docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_agent_api11_part2.py     # writes tests/parity/agent/api11_part2_*.expected.json.gz"""

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/agent"

ID = "7c2b0000-0000-4000-8000-000000000001"
LIST, MARK, UNMARK = "vat-filings.list", "vat-filings.mark", "vat-filings.unmark"
PROPOSAL, BOOK = "reports.vat-settlement-proposal", "vat.book-settlement"
IDS = [LIST, MARK, UNMARK, PROPOSAL, BOOK]
PERIOD_OPS = [MARK, UNMARK, PROPOSAL, BOOK]

YEARLY = {"period_type": "yearly", "year": 2026, "period": 1}
QUARTER = {"period_type": "quarterly", "year": 2026, "period": 2}
MONTH = {"period_type": "monthly", "year": 2026, "period": 3}
FILED = {**QUARTER, "filed_on": "2026-08-10"}
FINGERPRINT = "3f9a" * 16

TITLES: list[list[Any]] = [[op, {**period, "filed_on": "2026-08-10"}] for op in (MARK, UNMARK, BOOK) for period in (YEARLY, QUARTER, MONTH)]
STAGED: list[list[Any]] = [
  *(
    [MARK, FILED, preview]
    for preview in (
      {},
      {"lock_offer": None},
      {"lock_offer": {"through": "2026-06-30", "open_year_end": None}},
      {"lock_offer": {"through": "2026-06-30", "open_year_end": "2025-12-31"}},
    )
  ),
  [UNMARK, QUARTER, {"current": None}],
  *(
    [BOOK, input_, preview]
    for input_ in (QUARTER, {**QUARTER, "expected_fingerprint": "0" * 64})
    for preview in ({}, {"fingerprint": FINGERPRINT}, {"fingerprint": None})
  ),
]

PARSED: list[list[Any]] = [
  *([LIST, body] for body in ({}, {"x": 1}, None, [])),
  *([op, body] for op in PERIOD_OPS for body in ({}, None, FILED, {**FILED, "unknown": 1})),
  *([op, {**FILED, "period_type": value}] for op in PERIOD_OPS for value in ("yearly", "monthly", "weekly", None)),
  *([op, {**FILED, "year": value}] for op in PERIOD_OPS for value in (1999, 2000, 2100, 2101, "2026", "", "x", 2026.5, None)),
  *(
    [op, {**FILED, "period_type": kind, "period": value}]
    for op in PERIOD_OPS
    for kind in ("monthly", "quarterly", "yearly")
    for value in (0, 1, 4, 5, 12, 13, "2", True)
  ),
  *([op, {**FILED, "fiscal_period_id": value}] for op in PERIOD_OPS for value in (ID, "x", None)),
  *([op, {**FILED, "expected_fingerprint": value}] for op in (PROPOSAL, BOOK) for value in (FINGERPRINT, FINGERPRINT.upper(), "3f9a", None, 1)),
  *([MARK, {**FILED, "filed_on": value}] for value in ("2026-02-30", "1899-01-01", "20260810", "", None)),
  *([MARK, {**FILED, "reference": value}] for value in (" ABC123 ", "", "x" * 200, "x" * 201, None, 1)),
  [MARK, {**QUARTER, "period": 9}],
]

LINE = {"description": "Konsulttid", "quantity": 2, "unit": "tim", "unit_price": 1000.5}
INVOICE = {"customer_id": "c-1", "invoice_date": "2026-06-15", "due_date": "2026-07-15", "items": [LINE]}
TEXTS = ("our_reference", "your_reference", "notes", "payment_link_url", "payment_cash_account_id")
PARAMS: list[list[Any]] = [
  *(
    [body]
    for body in (
      INVOICE,
      {},
      None,
      {**INVOICE, "unknown": 1},
      {**INVOICE, "customer_id": ""},
      {**INVOICE, "items": []},
      {**INVOICE, "items": None},
      {**INVOICE, "items": [{}]},
      {**INVOICE, "items": [{**LINE, "description": " "}, {**LINE, "vat_rate": 101}]},
      {**INVOICE, "items": [{**LINE, "vat_rate": 25, "dimensions": {"1": "NORR"}, "revenue_account": "3001"}]},
      {**INVOICE, "items": [{"line_type": "text", "description": "", "quantity": 0, "unit": "", "unit_price": 0}]},
      {**INVOICE, "document_type": "quote"},
      {**INVOICE, "document_type": "quote", "valid_until": "2026-07-01"},
      {**INVOICE, "document_type": "quote", "customer_id": ""},
      {**INVOICE, "document_type": "proforma"},
      {**INVOICE, "document_type": None},
      {**INVOICE, "valid_until": "2026-02-30"},
      {**INVOICE, "valid_until": None},
      {**INVOICE, "invoice_date": "2026-13-01", "due_date": "x"},
      {**INVOICE, "default_dimensions": {"1": "NORR"}},
      {**INVOICE, "default_dimensions": "x"},
      {**INVOICE, "default_dimensions": None},
      *({**INVOICE, "currency": value} for value in ("EUR", "XXX", None)),
      *({**INVOICE, "invoice_marking": value} for value in ("PO 1", "x" * 200, "x" * 201, None)),
      *({**INVOICE, "qr_mode": value} for value in ("none", "swish", "payment_link", "x", None, 1)),
      *({**INVOICE, "delivery_address": value} for value in ({"city": " Lund "}, {}, None, {"country": "zz"}, "x")),
      *({**INVOICE, field: value} for field in TEXTS for value in ("x", "", None, 1)),
    )
  )
]

ERRORS = ["Personnummer krävs för ROT-avdrag."]
TOLD: list[list[Any]] = [
  ["INVOICE_CREATE_VAT_RULE_VIOLATION", {"attemptedRate": 25, "allowedRates": [0], "customerType": "eu_business"}],
  ["INVOICE_CREATE_VAT_RULE_VIOLATION", {"attemptedRate": 7.5, "allowedRates": [25, 12, 6, 0], "customerType": "individual"}],
  ["INVOICE_CREATE_VAT_RULE_VIOLATION", {"attemptedRate": 25}],
  ["INVOICE_CREATE_VAT_RULE_VIOLATION"],
  ["INVOICE_CREATE_POSTING_ACCOUNT_VAT_CONFLICT", {"account": "1660", "vatRate": 25}],
  ["INVOICE_CREATE_POSTING_ACCOUNT_VAT_CONFLICT", {}],
  ["INVOICE_CREATE_POSTING_ACCOUNT_VAT_CONFLICT"],
  *(
    ["INVOICE_CREATE_ROT_RUT_VALIDATION", details]
    for details in (
      {"reason": "document_type", "documentType": "quote", "errors": ERRORS, "warnings": []},
      {"errors": [*ERRORS, "Ange arbetstimmar."], "warnings": ["x"]},
      {"errors": [], "warnings": []},
      {},
    )
  ),
  ["INVOICE_CREATE_ROT_RUT_VALIDATION"],
  ["INVOICE_CREATE_REVENUE_ACCOUNT_INVALID", {"invalidAccounts": ["3999"]}],
  ["INVOICE_CREATE_ARTICLE_INVALID", {"invalidArticleIds": [ID], "ö": None, "n": 1.5}],
  ["INVOICE_CREATE_ACCRUAL_INVALID", {"reason": "document_type", "documentType": "quote"}],
  ["NO_SUCH_CODE", {"a": [1, "b"]}],
  ["NO_SUCH_CODE"],
]


def record(export: str, name: str, cases: list[list[Any]]) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json") as fixture:
    json.dump({"cases": [{"args": args} for args in cases]}, fixture)
    fixture.flush()
    out = OUT / f"api11_part2_{name}.expected.json.gz"
    # react-server: the services the operations import are server-only.
    command = ["node", str(HERE / "run.mjs"), "parity:agent_api11_part2_oracle.ts", export, fixture.name, "--conditions", "react-server", "--out", str(out)]
    subprocess.run(command, check=True)


record("ids", "ids", [[]])
record("shape", "shapes", [[op] for op in IDS])
record("inputOutline", "input_fields", [[op] for op in IDS])
record("outputOutline", "output_fields", [[op] for op in IDS])
record("title", "titles", TITLES)
record("staged", "staged", STAGED)
record("parse", "inputs", PARSED)
record("invoiceParams", "invoice_params", PARAMS)
record("refusalText", "refusal_texts", TOLD)
print(len(PARSED), "inputs", len(PARAMS), "invoice params")
