"""Re-record the parity pins of bookkeeping.api.18.

  docs/port/tools/parity/setup.sh                             # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_api18.py  # writes the *.expected.json.gz files

Covers posting/evidence.ts (cleanBusinessEventEvidence over valid, invalid and oversized fields, jsonbTextBytes),
posting/categories.ts (isBusinessEventCategory over every key and purchase code), posting/mode.ts and posting/project.ts
(projectBusinessEvent over every source type, with and without a source id and an import batch). The grids are fixed, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import re
import tempfile
from pathlib import Path

from record_bookkeeping_api15 import record
from record_bookkeeping_api17_part2 import ACCOUNTED, EVIDENCE, FIELDS, OP
from record_bookkeeping_delta19_owner_values import OUT

SMILE = "\U0001f600"
UUIDS = (OP, OP.upper(), "00000000-0000-0000-0000-000000000000", "not-a-uuid", OP + "\n", 1)
EVENT_FIELDS: list[object] = [
  *[{key: v} for key in ("document_id", "inbox_item_id", "counterparty_template_id", "rule_id") for v in UUIDS],
  *[{key: v} for key in ("proposal_id", "template_id") for v in ("", "p", "p" * 120, "p" * 121, SMILE * 60, SMILE * 61, 5)],
  *[{"link_basis": v} for v in ("user_created", "agent_autonomous_within_grant", "made_up", 3, ["user_created"])],
  *[{"link_evidence": v} for v in (*EVIDENCE, *FIELDS, "x", ["x"], [], None)],
  *[{"direction": v} for v in ("in", "out", "both", True)],
  *[{"file_hash": v} for v in ("a" * 64, "A" * 64, "a" * 63, "0" * 64 + "\n", "paritet-2026.se")],
  *[{"voucher_count": v} for v in (0, 4, 4.0, 2.5, -1, 2**53 - 1, 2**53, "4", True)],
  {"supplier_name": "Telia Sverige AB", "personnummer": "never-stored", "direction": "in"},
  # Over the cap: the link evidence goes first, then everything.
  {"document_id": OP, "proposal_id": "å" * 120, "link_evidence": {"reference": "\u0001" * 200, "rule_id": "\u0001" * 120}},
  {"document_id": OP, "proposal_id": "\u0001" * 120, "template_id": "\u0001" * 120, "link_evidence": {"rule_id": "r"}},
  {},
  None,
]
JSON_VALUES: list[object] = [
  {},
  [],
  None,
  "å",
  {"a": 1, "b": [1, 2]},
  {"å": "ö", "n": None},
  {"a": {"b": {"c": [{}, {"d": 0.1}, []]}}, "e": True},
  [1e21, 1e-7, 0.5, 100],
  {"q": '"\\\n\u0001'},
]
MODES = ("", " ", "off", "shadow", " Strict ", "STRICT", "on", "true", "\ufeffshadow\u00a0", "shadow strict")


def main() -> None:
  posting = "src/lib/posting"
  keys = re.findall(r"key: '([a-z._]+)'", (ACCOUNTED / posting / "categories.ts").read_text())
  codes = re.findall(r"^  '([a-z._]+)',$", (ACCOUNTED / "src/lib/categories/purchase-categories.ts").read_text(), re.M)
  categories: list[object] = [*keys, *codes, *(f"{key}.saas" for key in keys), *(code + ".x" for code in codes), *(c.replace(".", "_") for c in keys)]
  kinds = (ACCOUNTED / posting / "kinds.ts").read_text()
  source_types = re.findall(r"^  ([a-z_]+): '[a-z_.]+',$", kinds, re.M)
  entries: list[object] = [
    {"id": "je-1", "source_type": source_type, "source_id": source_id, "entry_date": "2025-03-14", **batch}
    for source_type in [*source_types, "from_the_future", ""]
    for source_id in (OP, None, "")
    for batch in ({}, {"import_batch_id": None}, {"import_batch_id": OP})
  ]
  recordings: list[tuple[str, str, str, list[list[object]]]] = [
    (f"{posting}/evidence.ts", "cleanBusinessEventEvidence", "clean_business_event_evidence", [[raw] for raw in EVENT_FIELDS]),
    (f"{posting}/evidence.ts", "jsonbTextBytes", "jsonb_text_bytes", [[value] for value in JSON_VALUES]),
    (f"{posting}/categories.ts", "isBusinessEventCategory", "is_business_event_category", [[value] for value in [*categories, None, 42, ""]]),
    (f"{posting}/mode.ts", "postingEventsMode", "posting_events_mode", [[{"POSTING_EVENTS": mode}] for mode in MODES]),
    (f"{posting}/project.ts", "projectBusinessEvent", "project_business_event", [[entry] for entry in entries]),
  ]
  with tempfile.TemporaryDirectory() as directory:
    for module, export, name, cases in recordings:
      record(module, export, cases, OUT / f"api18_{name}.expected.json.gz", Path(directory))


if __name__ == "__main__":
  main()
