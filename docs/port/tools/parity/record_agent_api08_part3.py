"""Record the journal entry operations from Accounted (agent.api.08 part 3, PLAN §6.2).

docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_agent_api08_part3.py     # writes tests/parity/agent/api08_part3_*.expected.json.gz"""

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/agent"

ID = "7c2b0000-0000-4000-8000-000000000001"
OTHER = "7c2b0000-0000-4000-8000-000000000002"
METADATA, STRIKE, REDATE, UPDATE, CANCEL, NOTE, MARK, CLEAR, BATCH, LOG = (
  f"journal-entries.{verb}"
  for verb in (
    "correct-metadata",
    "strike-lines",
    "redate",
    "update-draft",
    "cancel-draft",
    "set-note",
    "set-no-document-required",
    "clear-no-document-required",
    "batch-no-document-required",
    "rattelse-log",
  )
)
IDS = [METADATA, STRIKE, REDATE, UPDATE, CANCEL, NOTE, MARK, CLEAR, BATCH, LOG]
ENTRY = {"journal_entry_id": ID}

NOTED = {
  "journal_entry_id": ID,
  "voucher_series": "A",
  "voucher_number": 142,
  "entry_date": "2026-05-12",
  "description": "Bankavgift maj",
  "status": "posted",
  "old_notes": None,
  "new_notes": "Godkänd av Anna",
}
NOTES: list[dict[str, Any]] = [
  NOTED,
  {**NOTED, "new_notes": None, "old_notes": "Gammal"},
  {**NOTED, "voucher_number": 0, "status": "draft"},
  {**NOTED, "voucher_number": None, "new_notes": None},
  {**NOTED, "voucher_series": None, "entry_date": None},
  {**NOTED, "voucher_series": ""},
]
TITLES: list[list[Any]] = [
  *([op, ENTRY] for op in (METADATA, STRIKE, CANCEL, NOTE)),
  [REDATE, {**ENTRY, "new_entry_date": "2025-07-03"}],
  [REDATE, ENTRY],
  *([NOTE, ENTRY, preview] for preview in (*NOTES, {})),
  *([BATCH, {"journal_entry_ids": ids}] for ids in ([ID], [ID, ID], [ID, OTHER, ID], [], ID)),
]
STAGED: list[list[Any]] = [[NOTE, {**ENTRY, "notes": preview["new_notes"]}, preview] for preview in NOTES]

COST: dict[str, Any] = {"account_number": "6570", "debit_amount": 60, "credit_amount": 0}
BANK: dict[str, Any] = {"account_number": "1930", "debit_amount": 0, "credit_amount": 60}
LINES: list[dict[str, Any]] = [
  {"account_number": "657"},
  {"account_number": 6570},
  {"debit_amount": -1},
  {"debit_amount": "60"},
  {"credit_amount": 60},
  {"debit_amount": None},
  {"debit_amount": 60.55},
  {"line_description": "x" * 500},
  {"line_description": "x" * 501},
  {"line_description": None},
  {"dimensions": {"1": "K1", "6": "P001"}},
  {"dimensions": {"x": "K1"}},
  {"dimensions": {"1": "x" * 41}},
  {"dimensions": None},
  {"currency": "EUR", "amount_in_currency": 5, "exchange_rate": 11.5, "tax_code": "MP1", "cost_center": " K1 ", "project": "P"},
  {"exchange_rate": 0},
  {"cost_center": "x" * 41},
  {"unknown": 1},
]
DRAFT: dict[str, Any] = {
  **ENTRY,
  "fiscal_period_id": OTHER,
  "entry_date": "2026-05-12",
  "description": "Bankavgift maj 2026",
  "lines": [COST, BANK],
}
REASONS: list[dict[str, Any]] = [
  {},
  {"reason": " Avskrivning enligt plan "},
  {"reason": None},
  {"reason": "  "},
  {"reason": "x" * 200},
  {"reason": " " + "x" * 200},
  {"reason": "x" * 201},
  {"reason": 1},
]
PARSED: list[list[Any]] = [
  *([op, {}] for op in IDS),
  *([op, {"journal_entry_id": entry}] for op in IDS for entry in (ID, "x", None)),
  *(
    [METADATA, {**ENTRY, **body}]
    for body in (
      {"description": " Hyra "},
      {"description": "  "},
      {"description": "x" * 500},
      {"description": "x" * 501},
      {"description": None},
      {"entry_date": "2026-09-01"},
      {"entry_date": "2026-9-1"},
      {"entry_date": None},
      {"description": "Hyra", "entry_date": "2026-09-01", "unknown": 1},
      {"description": "", "entry_date": "x"},
    )
  ),
  *([STRIKE, {**ENTRY, "strike_line_ids": ids}] for ids in ([OTHER], [], ["x"], None, [ID] * 200, [ID] * 201)),
  *([STRIKE, {**ENTRY, "lines": lines}] for lines in ([], [COST], None, [COST] * 100, [COST] * 101, [{}])),
  *([STRIKE, {**ENTRY, "lines": [{**COST, **line}]}] for line in LINES),
  *([REDATE, {**ENTRY, "new_entry_date": day}] for day in ("2025-07-03", "2025-7-3", "", None)),
  *([REDATE, {**ENTRY, "new_entry_date": "2025-07-03", "allow_deep_chain": deep}] for deep in (True, False, None, "true")),
  *([UPDATE, {**DRAFT, "lines": [{**COST, **line}, BANK]}] for line in LINES),
  *(
    [UPDATE, {**DRAFT, **body}]
    for body in (
      {},
      {"fiscal_period_id": "x"},
      {"entry_date": "2026-5-12"},
      {"description": ""},
      {"description": "  "},
      {"voucher_series": "B"},
      {"voucher_series": "b"},
      {"voucher_series": None},
      {"notes": "x" * 2000},
      {"notes": "x" * 2001},
      {"notes": None},
      {"lines": [COST]},
      {"source_type": "import", "source_id": "x", "bank_booking_context": []},
      {"fiscal_period_id": "x", "entry_date": "x", "description": "", "voucher_series": "bb", "notes": 1, "lines": []},
    )
  ),
  *([NOTE, {**ENTRY, "notes": note}] for note in ("Godkänd", "", "  ", None, "x" * 2000, "x" * 2001, 1)),
  *([MARK, {**ENTRY, **body}] for body in REASONS),
  *([BATCH, {"journal_entry_ids": [ID], **body}] for body in REASONS),
  *([BATCH, {"journal_entry_ids": ids}] for ids in ([ID, OTHER, ID], [], ["x"], ID, [ID] * 500, [ID] * 501)),
]


def record(export: str, name: str, cases: list[list[Any]]) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json") as fixture:
    json.dump({"cases": [{"args": args} for args in cases]}, fixture)
    fixture.flush()
    out = OUT / f"api08_part3_{name}.expected.json.gz"
    # react-server: the services the operations import are server-only.
    command = ["node", str(HERE / "run.mjs"), "parity:agent_api08_part3_oracle.ts", export, fixture.name, "--conditions", "react-server", "--out", str(out)]
    subprocess.run(command, check=True)


record("ids", "ids", [[]])
record("shape", "shapes", [[op] for op in IDS])
record("inputOutline", "input_fields", [[op] for op in IDS])
record("outputOutline", "output_fields", [[op] for op in IDS])
record("title", "titles", TITLES)
record("staged", "staged", STAGED)
record("parse", "inputs", PARSED)
print(len(PARSED), "inputs")
