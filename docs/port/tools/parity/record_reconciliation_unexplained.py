"""Records the unexplained checks and their registry (reconciliation.api.05, .06) against Node (reconciliation_unexplained_oracle.ts):

  unexplained_checks.expected.json.gz       each scenario's rows, the reports the checks read, and every check's results
                                            and breakdowns, and what the registry answers
  unexplained_definitions.expected.json.gz  the checks' definitions

Usage: python3 docs/port/tools/parity/record_reconciliation_unexplained.py (after setup.sh)
"""

import json
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/reconciliation"


def record(tmp: Path, export: str, cases: list[list[object]], out: Path) -> None:
  inputs = tmp / f"{export}.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  # The skattekonto connection's ombud read reaches a server-only module.
  command = ["node", str(HERE / "run.mjs"), "parity:reconciliation_unexplained_oracle.ts", export, str(inputs), "--out", str(out)]
  subprocess.run([*command, "--conditions", "react-server"], check=True)


def main() -> None:
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    record(tmp, "scenarioNames", [[]], tmp / "names.json")
    names = json.loads((tmp / "names.json").read_text())["cases"][0]["result"]
    record(tmp, "checkScenario", [[name] for name in names], OUT / "unexplained_checks.expected.json.gz")
    record(tmp, "definitions", [[]], OUT / "unexplained_definitions.expected.json.gz")


if __name__ == "__main__":
  main()
