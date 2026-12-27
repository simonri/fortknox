"""Record the closing.api.04 (part 2) fixture from Accounted (PLAN §6.2): the year's proposed planenlig avskrivning over
registers of plain, unit-planned and K3 component assets.

  docs/port/tools/parity/setup.sh                                      # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_closing_api04_proposal.py      # writes depreciation_proposal.expected.json.gz
"""

import json
import os
import random
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

from record_closing_api04_disposal import HERE, OUT, PERIODS, disposal_plan

type Row = dict[str, object]

BY_ID = {period["id"]: {**period, "name": period["id"][3:]} for period in PERIODS}


def registers() -> Iterator[list[object]]:
  """The disposal plans' assets with their history, three to a register."""
  rng = random.Random("closing.api.04 proposals")
  drawn = [case[0] for case in disposal_plan()]
  for start in range(0, len(drawn), 3):
    tables: dict[str, list[Row]] = {"fiscal_periods": list(BY_ID.values()), "assets": [], "depreciation_schedules": [], "depreciation_schedule_components": []}
    for number, case in enumerate(drawn[start : start + 3]):
      key = f"a-{number}"
      disposed = rng.choice([None, None, None, None, "2025-06-30", "2026-08-31"])
      components = [{**row, "id": f"{key}-{row['id']}"} for row in case["asset"]["components"]]
      adjustments = [
        {**row, "asset_id": key, "component_id": row["component_id"] and f"{key}-{row['component_id']}"} for row in case["asset"]["value_adjustments"]
      ]
      tables["assets"].append({**case["asset"], "id": key, "disposed_at": disposed, "components": components, "value_adjustments": adjustments})
      for row in case["schedules"]:
        period = BY_ID[row["fiscal_period_id"]]
        dates = {"period_start": period["period_start"], "period_end": period["period_end"]}
        tables["depreciation_schedules"].append({**row, "id": f"{key}-{row['id']}", "asset_id": key, "fiscal_period": dates})
      for row in case.get("componentSplits", []):
        tables["depreciation_schedule_components"].append({**row, "schedule_id": f"{key}-{row['schedule_id']}", "component_id": f"{key}-{row['component_id']}"})
    yield [tables, rng.choice(["fp-2025", "fp-2026", "fp-2026", "fp-2027"])]


def main() -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "proposal.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in registers()]}))
    out = OUT / "depreciation_proposal.expected.json.gz"
    command = ["node", str(HERE / "run.mjs"), str(HERE / "closing_depreciation_proposal_oracle.ts"), "proposal", str(inputs), "--out", str(out)]
    subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


if __name__ == "__main__":
  main()
