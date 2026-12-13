"""Re-record documents.api.05's parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                               # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_documents_api05.py   # writes the *.expected.json.gz files

| Fixture (documents/)        | TS                                               | Python (api.documents.)                          |
| --------------------------- | ------------------------------------------------ | ------------------------------------------------ |
| link_holder_reason_sv       | link-holder.ts#documentHeldElsewhereReasonSv     | link_holder.document_held_elsewhere_reason_sv    |
| link_holder_reason_en       | link-holder.ts#documentHeldElsewhereReasonEn     | link_holder.document_held_elsewhere_reason_en    |

Pinned by services/api/src/api/tests/parity/documents/test_parity_link_holder.py. The holders are a fixed grid (no
holder, every status the refusal names and some it does not, numbered and draft verifikat, series casing), so a
re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/documents"

STATUSES = ["posted", "reversed", "draft", "cancelled", None]
VOUCHERS = [("A", 12), ("b", 3), ("", 7), (None, 1), ("A", None), ("A", 0), (None, None)]


def holders() -> list[object]:
  grid: list[object] = [None]
  for status in STATUSES:
    for series, number in VOUCHERS:
      grid.append({"journal_entry_id": "je-holder", "status": status, "voucher_series": series, "voucher_number": number})
  return grid


def record(export: str, name: str) -> None:
  cases = [{"args": [holder]} for holder in holders()]
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": cases}, f)
  subprocess.run(["node", str(RUN), "src/lib/documents/link-holder.ts", export, f.name, "--out", str(OUT / f"{name}.expected.json.gz")], check=True)


if __name__ == "__main__":
  record("documentHeldElsewhereReasonSv", "link_holder_reason_sv")
  record("documentHeldElsewhereReasonEn", "link_holder_reason_en")
