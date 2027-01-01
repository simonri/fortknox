"""Record the supplier invoice action and supplier payment batch operations from Accounted (agent.api.10 part 3, PLAN §6.2).

docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_agent_api10_part3.py     # writes tests/parity/agent/api10_part3_*.expected.json.gz"""

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/agent"

ID = "7c2b0000-0000-4000-8000-000000000001"
OTHER = "7c2b0000-0000-4000-8000-000000000002"
DELETE, UNCREDIT, UPDATE, MOVE, ENTERED = ACTIONS = [
  f"supplier-invoices.{verb}" for verb in ("delete", "uncredit", "update", "update-item-account", "mark-bank-entered")
]
PREVIEW, CREATE, LIST, GET, FILE, CANCEL = BATCHES = [f"supplier-payment-batches.{verb}" for verb in ("preview", "create", "list", "get", "file", "cancel")]
IDS = [*ACTIONS, *BATCHES]

INVOICE = {"supplier_invoice_id": ID}
BATCH = {"supplier_payment_batch_id": ID}
LINE = {**INVOICE, "supplier_invoice_item_id": OTHER, "account_number": "6550"}
ITEMS = {"items": [INVOICE]}
HASH = "0123456789abcdef" * 4
PIN = {**INVOICE, "payee_fingerprint": HASH, "amount": 737.5}
DATES = ("2026-10-15", "2026-02-31", "2026-1-5", "15/10/2026", "", None, 20261015)

TITLES: list[list[Any]] = [
  [DELETE, INVOICE, {}],
  [UNCREDIT, INVOICE, {}],
  [UPDATE, INVOICE],
  *(
    [UPDATE, INVOICE, preview]
    for preview in (
      {},
      {"supplier_invoice_number": "55012", "arrival_number": 118},
      {"supplier_invoice_number": None, "arrival_number": 118},
      {"supplier_invoice_number": None, "arrival_number": None},
      {"supplier_invoice_number": "", "arrival_number": 118},
      {"supplier_invoice_number": " 55 ", "arrival_number": 0},
      {"arrival_number": 0},
    )
  ),
  [MOVE, LINE],
  *([CREATE, {"items": [INVOICE] * count}] for count in (0, 1, 2, 100)),
  [CREATE, {}],
  [CANCEL, BATCH],
]

PINNED: list[list[Any]] = [
  [CREATE, ITEMS, {"items": [{**INVOICE, "amount": 737.5, "payee": {"type": "bankgiro", "label": "BG 5050-1055", "fingerprint": HASH}}]}],
  [CREATE, {**ITEMS, "confirm_already_batched": True, "expected_payees": [PIN]}, {"items": [{**INVOICE, "amount": 5000, "payee": {"fingerprint": HASH}}]}],
  [CREATE, ITEMS, {"items": [{**INVOICE, "amount": 1, "payee": {}}, {"supplier_invoice_id": OTHER, "amount": 0.1}]}],
  [CREATE, ITEMS, {"items": []}],
  [CREATE, ITEMS, {"items": None}],
  [CREATE, ITEMS, {}],
]

PARSED: list[list[Any]] = [
  *([op, body] for op in IDS for body in ({}, INVOICE, BATCH, {**INVOICE, **BATCH, "unknown": 1}, {"supplier_invoice_id": "x"}, {"supplier_payment_batch_id": None})),
  *([UPDATE, {**INVOICE, key: value}] for key in ("due_date", "delivery_date", "invoice_date") for value in DATES),
  *([UPDATE, {**INVOICE, key: value}] for key in ("payment_reference", "notes", "supplier_invoice_number") for value in ("55012", " 55012 ", "", "x" * 300, None, 1)),
  [UPDATE, {**INVOICE, "auto_debit": True}],
  *([MOVE, {**LINE, "account_number": account}] for account in ("6550", "655", "65500", "65a0", 6550, "", None)),
  *([MOVE, {**LINE, "supplier_invoice_item_id": line}] for line in ("line-1", None)),
  *([ENTERED, {**INVOICE, "entered": entered}] for entered in (True, False, "true", None)),
  *([PREVIEW, {"supplier_invoice_ids": ids}] for ids in ([ID], [ID, OTHER], [], [ID] * 100, [ID] * 101, ["x"], [ID, None], ID, None)),
  *([PREVIEW, {"supplier_invoice_ids": [ID], "format": form}] for form in ("pain001", "bg_lb", "xml", None)),
  *([CREATE, {"items": items}] for items in ([INVOICE], [], [INVOICE] * 100, [INVOICE] * 101, [{}], [{"supplier_invoice_id": "x"}], [None], INVOICE, None)),
  *([CREATE, {"items": [{**INVOICE, "amount": amount}]}] for amount in (5000, 737.5, 0.004, 0, -1, "1", None)),
  *([CREATE, {"items": [{**INVOICE, "payment_date": date}]}] for date in DATES),
  *([CREATE, {**ITEMS, "format": form}] for form in ("pain001", "bg_lb", "xml")),
  *([CREATE, {**ITEMS, "confirm_already_batched": confirm}] for confirm in (True, False, "true", None)),
  *([CREATE, {**ITEMS, "expected_payees": pins}] for pins in ([PIN], [], [PIN] * 101, None)),
  *([CREATE, {**ITEMS, "expected_payees": [{**PIN, "payee_fingerprint": value}]}] for value in (HASH.upper(), HASH[1:], "", None)),
  *([CREATE, {**ITEMS, "expected_payees": [{**PIN, "amount": amount}]}] for amount in (0, -1, 5000, None)),
  *([LIST, {"status": status}] for status in ("created", "cancelled", "all", "paid", "", None)),
  *([LIST, {"limit": limit}] for limit in (1, 100, 101, 0, "10", 2.5, "x", "", None)),
  *([LIST, {"cursor": cursor}] for cursor in ("abc", "", None, 1)),
]

IBANS = ("SE3550000000054910000003", "SE35 5000 0000 0549 1000 0003", "", " ", "SE35", "SE35500", "SE355000", "SE35\u00a05000\t00", "NO9386011117947")


def record(export: str, name: str, cases: list[list[Any]]) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json") as fixture:
    json.dump({"cases": [{"args": args} for args in cases]}, fixture)
    fixture.flush()
    out = OUT / f"api10_part3_{name}.expected.json.gz"
    # react-server: the services the operations import are server-only.
    command = ["node", str(HERE / "run.mjs"), "parity:agent_api10_part3_oracle.ts", export, fixture.name, "--conditions", "react-server", "--out", str(out)]
    subprocess.run(command, check=True)


record("ids", "ids", [[]])
record("shape", "shapes", [[op] for op in IDS])
record("inputOutline", "input_fields", [[op] for op in IDS])
record("outputOutline", "output_fields", [[op] for op in IDS])
record("title", "titles", TITLES)
record("pinned", "pinned", PINNED)
record("parse", "inputs", PARSED)
record("maskIban", "ibans", [[iban] for iban in IBANS])
print(len(PARSED), "inputs")
