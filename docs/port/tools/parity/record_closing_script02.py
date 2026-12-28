"""Record the closing.script.02 fixture from Accounted (PLAN §6.2): the simulated company's plan and answer key for a
number of seeds.

  docs/port/tools/parity/setup.sh                                 # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_closing_script02.py    # writes sim_company.expected.json.gz
"""

import json
import os
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/closing/sim_company.expected.json.gz"

CASES = [[20240101, "small"], [20240101, "full"], [0, "small"], [1, "small"], [2**32 - 1, "small"], [2**32 + 7, "small"], *([seed, "small"] for seed in range(1000, 1010))]


def main() -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "sim_company.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in CASES]}))
    subprocess.run(
      ["node", str(HERE / "run.mjs"), str(HERE / "closing_sim_oracle.ts"), "simCompany", str(inputs), "--out", str(OUT)], check=True, env={**os.environ, "TZ": "UTC"}
    )


if __name__ == "__main__":
  main()
