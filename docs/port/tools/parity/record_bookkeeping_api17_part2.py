"""Re-record the parity pins of bookkeeping.api.17 part 2.

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_api17_part2.py  # writes the *.expected.json.gz files

Covers link-basis.ts (resolveLinkBasis over every door, scope and evidence; cleanEvidence and readLinkBasis over valid,
invalid and oversized fields; linkBasisForReconciliationMethod), mapping-version.ts over every rule source and
year-end-business-events.ts, every builder. The grids are fixed, so a re-record against the same Accounted commit
reproduces the files byte for byte.
"""

import re
import tempfile
from itertools import product
from pathlib import Path

from record_bookkeeping_api15 import record
from record_bookkeeping_delta19_owner_values import OUT

ACCOUNTED = Path("/home/simon/.cache/fortknox/accounted-f55bc8614")
LINKS = "src/lib/links/link-basis.ts"
EVENTS = "src/lib/core/bookkeeping/year-end-business-events.ts"
OP = "6f1c2a5e-3b7d-4c1a-9e2f-0a1b2c3d4e5f"

DOORS = ["user_confirmed", "user_created", "rule_ocr_reference", "rule_amount_date", "rule_counterparty", "import_carried_over", "system_derived"]
ACTORS = [None, "user", "api_key", "mcp_oauth", "service_account", "agent_chat", "cron", "system"]
EVIDENCE: list[object] = [
  {},
  {"score": 0.9},
  {"rule_id": "auto_reference", "reference": "12345", "receipt_id": OP.upper(), "source_system": "stripe"},
  {"rule_id": "auto_exact", "bogus": "x", "score": 7, "receipt_id": "not-a-uuid"},
  {"rule_id": None, "reference": ""},
  {"pending_operation_id": "11111111-1111-9111-8111-111111111111"},
  {"pending_operation_id": OP, "score": 0},
]
FIELDS: list[object] = [
  *[{"rule_id": v} for v in ("r" * 120, "r" * 121, "\U0001f600" * 60, "\U0001f600" * 60 + "x", " ", 5, True, ["a"])],
  *[{"reference": v} for v in ("x" * 200, "x" * 201, "å", "\u0001" * 200)],
  *[{"score": v} for v in (0, 1, 0.5, 1.0000001, -0.1, "0.5", True, False)],
  *[{"receipt_id": v} for v in (OP, "00000000-0000-0000-0000-000000000000", "6f1c2a5e-3b7d-0c1a-9e2f-0a1b2c3d4e5f", OP + "\n", 1)],
  *[{"source_system": v} for v in ("s" * 60, "s" * 61)],
  {"rule_id": "\u0001" * 120, "reference": "\u0001" * 200, "source_system": "\u0001" * 60},
  {"rule_id": "r" * 120, "reference": "x" * 200, "score": 1, "receipt_id": OP, "pending_operation_id": OP, "source_system": "s" * 60},
]
ROWS: list[object] = [
  None,
  {},
  {"link_basis": None, "link_evidence": None},
  {"link_basis": "guessed", "link_evidence": ["x"]},
  {"link_basis": "agent_autonomous_within_grant", "link_evidence": "x"},
  *[{"link_basis": "rule_amount_date", "link_evidence": e} for e in EVIDENCE],
]
BASES: list[object] = [
  {"link_basis": "user_created", "link_evidence": None},
  {"link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": OP, "score": 0.5}},
  {"link_basis": "rule_amount_date", "link_evidence": {"rule_id": "auto_exact"}},
]
CONTEXTS: list[dict[str, object]] = [{}, *[{"linkBasis": basis} for basis in BASES]]
TAXES = [
  [],
  [{"kind": "output", "rate": 0.25, "taxCode": "05", "base": 1000, "amount": 250}, {"kind": "input", "rate": None, "taxCode": "48", "base": 80.5, "amount": 20.13}],
]


def main() -> None:
  sources = re.findall(r"^  (\w+): '", (ACCOUNTED / "src/lib/posting/mapping-version.ts").read_text(), re.M)
  year = {"fiscalPeriodId": "fp-1"}
  recordings: list[tuple[str, str, str, list[list[object]]]] = [
    (
      LINKS,
      "resolveLinkBasis",
      "resolve_link_basis",
      [[d, e, {"pendingOperationId": op, **({"actorType": a} if a else {})}] for d, a, op, e in product(DOORS, ACTORS, (None, OP), EVIDENCE)],
    ),
    (LINKS, "cleanEvidence", "clean_evidence", [[e] for e in [*EVIDENCE, *FIELDS]]),
    (LINKS, "readLinkBasis", "read_link_basis", [[r] for r in ROWS]),
    (
      LINKS,
      "linkBasisForReconciliationMethod",
      "reconciliation_method",
      [[m] for m in ("auto_reference", "auto_exact", "auto_date_range", "auto_fuzzy", "manual", None)],
    ),
    ("src/lib/posting/mapping-version.ts", "mappingVersion", "mapping_version", [[s, v] for s in sources for v in ("r1", None, "", "v" * 250)]),
    (EVENTS, "postingEvidence", "posting_evidence", [[b] for b in BASES]),
    (EVENTS, "systemDerivedLinkBasis", "system_derived_link_basis", [[c] for c in CONTEXTS]),
    (
      EVENTS,
      "yearEndClosingBusinessEvent",
      "year_end_closing_event",
      [[{**year, "periodEnd": "2025-12-31", "netResult": n, **c}] for n in (12345.67, -500, 0) for c in CONTEXTS],
    ),
    (EVENTS, "openingBalanceBusinessEvent", "opening_balance_event", [[{**year, "id": OP, "periodStart": "2026-01-01", **c}] for c in CONTEXTS]),
    (
      EVENTS,
      "resultAppropriationBusinessEvent",
      "result_appropriation_event",
      [[{**year, "periodStart": "2026-01-01", "amount": n, **c}] for n in (12345.67, 0) for c in CONTEXTS],
    ),
    (
      EVENTS,
      "kontantmetodCutoffBusinessEvent",
      "kontantmetod_cutoff_event",
      [
        [{**year, "occurredOn": "2025-12-31", "amount": 1250, "taxAmounts": t, **m, **c}]
        for t, m, c in product(TAXES, ({}, {"manualLines": False}, {"manualLines": True}), CONTEXTS)
      ],
    ),
    (EVENTS, "yearEndStornoBusinessEvent", "year_end_storno_event", [[{**year, "occurredOn": "2026-02-01", "linkBasis": b}] for b in BASES]),
  ]
  with tempfile.TemporaryDirectory() as directory:
    for module, export, name, cases in recordings:
      record(module, export, cases, OUT / f"api17_{name}.expected.json.gz", Path(directory))


if __name__ == "__main__":
  main()
