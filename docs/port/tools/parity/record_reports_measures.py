"""Records the measure registry (reports.api.11) against Node (reports_measures_oracle.ts):

  measures.expected.json.gz       each scenario's company as rows, and what getMeasure and explainMeasure answer on it
  measure_list.expected.json.gz   listMeasures()

Usage: python3 docs/port/tools/parity/record_reports_measures.py (after setup.sh)
"""

import json
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/reports"


def record(tmp: Path, export: str, cases: list[list[object]], out: Path) -> None:
  inputs = tmp / f"{export}.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  subprocess.run(["node", str(HERE / "run.mjs"), "parity:reports_measures_oracle.ts", export, str(inputs), "--out", str(out)], check=True)


def main() -> None:
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    record(tmp, "scenarioNames", [[]], tmp / "names.json")
    names = json.loads((tmp / "names.json").read_text())["cases"][0]["result"]
    record(tmp, "measures", [[name] for name in names], OUT / "measures.expected.json.gz")
    record(tmp, "list", [[]], OUT / "measure_list.expected.json.gz")


if __name__ == "__main__":
  main()
