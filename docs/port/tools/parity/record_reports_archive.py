"""Re-record the full-archive coverage contract fixture from Accounted (PLAN §6.2; platform.tests.01).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_reports_archive.py       # writes the *.expected.json.gz file

| Fixture (under platform/)                | TS (parity:archive_oracle.ts)                       | Python                              |
| ---------------------------------------- | --------------------------------------------------- | ----------------------------------- |
| full_archive_contract.expected.json.gz   | fullArchiveContract (the three table lists)         | api.reports.full_archive_export     |

It takes no input, so a re-record against the same Accounted commit reproduces the file byte for byte.
"""

import json
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
PLATFORM = HERE.parents[3] / "services/api/src/api/tests/parity/platform"


def main() -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": []}]}))
    out = PLATFORM / "full_archive_contract.expected.json.gz"
    # The head module graph reaches a server-only import.
    subprocess.run(["node", str(RUN), "parity:archive_oracle.ts", "fullArchiveContract", str(inputs), "--out", str(out), "--conditions", "react-server"], check=True)


if __name__ == "__main__":
  main()
