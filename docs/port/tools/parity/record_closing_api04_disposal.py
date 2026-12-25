"""Record the closing.api.04 (part 1) fixtures from Accounted (PLAN §6.2): the plan of an asset disposal and the
jämkning of input VAT.

  docs/port/tools/parity/setup.sh                                      # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_closing_api04_disposal.py  # writes two .expected.json.gz
"""

import json
import os
import random
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/closing"

type Row = dict[str, object]

ACCOUNTS = {
  "immaterial": ("1090", "1099", "7810"),
  "building": ("1110", "1119", "7821"),
  "land": ("1130", "1118", "7820"),
  "equipment": ("1220", "1229", "7832"),
  "machinery": ("1210", "1219", "7831"),
}
PERIODS = [{"id": f"fp-{year}", "period_start": f"{year}-01-01", "period_end": f"{year}-12-31"} for year in range(2022, 2028)]
CURRENT = PERIODS[4]
COSTS = [30_000, 120_000.5, 199_999.99, 260_000, 1_000_000]


def component_row(rng: random.Random, index: int, acquired: str) -> Row:
  opening = rng.choice([0, 0, 1234.56])
  gone = rng.random() < 0.15
  return {
    "id": f"c-{index}",
    "name": f"Del {index}",
    "cost": rng.choice(COSTS),
    "useful_life_months": rng.choice([24, 60, 600, None]),
    "salvage_value": rng.choice([0, 0, 1000.01]),
    "acquisition_date": acquired,
    "depreciation_start_date": rng.choice([None, None, "2025-03-01"]),
    "opening_accumulated_depreciation": opening,
    "opening_depreciation_date": "2024-12-31" if opening else None,
    "derecognised_at": "2025-06-30" if gone else None,
    "derecognition_journal_entry_id": "je-gone" if gone else None,
    "sort_order": index,
    "created_at": "2024-01-01T10:00:00+00:00",
  }


def disposal_plan() -> Iterator[list[object]]:
  rng = random.Random("closing.api.04 disposal plans")
  for index in range(1500):
    category = rng.choice(list(ACCOUNTS))
    asset_account, accumulated, expense = ACCOUNTS[category]
    acquired = rng.choice(["2022-01-01", "2024-05-17", "2025-01-01", "2026-02-01"])
    components = [component_row(rng, n, acquired) for n in range(index % 4)] if category != "land" and rng.random() < 0.45 else []
    opening = rng.choice([0, 0, 0, 5000.25]) if category != "land" and acquired < "2025" else 0
    adjustments: list[Row] = []
    if rng.random() < 0.2:
      kind = {"kind": "impairment", "component_id": components[0]["id"] if components else None, "asset_id": "a-1"}
      adjustments.append(
        {**kind, "id": "v-1", "amount": rng.choice([1500.55, 9000]), "adjustment_date": rng.choice(["2025-12-31", "2026-06-30", "2026-12-31"])}
        | {"accumulated_account": rng.choice(["1218", "1118"]), "journal_entry": {"status": rng.choice(["posted", "posted", "reversed"])}}
      )
      if rng.random() < 0.3:
        adjustments.append({**adjustments[0], "id": "v-2", "kind": "reversal", "amount": rng.choice([1500.55, 500])})
    life = 0 if category == "land" else rng.choice([24, 36, 60, 120])
    asset: Row = {
      "id": "a-1",
      "name": "Tillgång",
      "category": category,
      "acquisition_date": acquired,
      "acquisition_cost": sum(c["cost"] for c in components) if components else rng.choice(COSTS),  # type: ignore[misc]
      "salvage_value": 0 if category == "land" else rng.choice([0, 0, 2500]),
      "useful_life_months": life,
      "depreciation_method": "linear",
      "depreciation_start_date": rng.choice([None, None, None, "2026-04-01"]) if category != "land" else None,
      "bas_asset_account": asset_account,
      "bas_accumulated_account": accumulated,
      "bas_expense_account": expense,
      "opening_accumulated_depreciation": opening,
      "opening_depreciation_date": "2024-12-31" if opening else None,
      "k3_components": None,
      "disposed_at": None,
      "components": components,
      "value_adjustments": adjustments,
    }

    schedules: list[Row] = []
    splits: list[Row] = []
    for period in PERIODS[:4]:
      if period["period_end"] < acquired or rng.random() < 0.2:
        continue
      parts = [{"schedule_id": f"s-{period['id']}", "component_id": c["id"], "amount": rng.choice([0, 600, 2400.5])} for c in components]
      planned = round(sum(p["amount"] for p in parts), 2) if components else rng.choice([1000, 6000, 12_000.5])  # type: ignore[misc]
      schedules.append(
        {"id": f"s-{period['id']}", "fiscal_period_id": period["id"], "planned_depreciation": planned, "journal_entry_id": rng.choice(["je", "je", "je", None])}
      )
      splits += parts
    draw = rng.random()
    if draw < 0.08:
      schedules.append({"id": "s-now", "fiscal_period_id": "fp-2026", "planned_depreciation": rng.choice([0, 6000, 3000]), "journal_entry_id": "je-now"})
      splits += [{"schedule_id": "s-now", "component_id": c["id"], "amount": 1000} for c in components]
    elif draw < 0.11:
      schedules.append({"id": "s-late", "fiscal_period_id": "fp-2027", "planned_depreciation": 10, "journal_entry_id": "je-late"})

    kind = rng.choice(["sale", "sale", "sale", "scrap", "business_transfer"])
    given: Row = {
      "disposal_type": kind,
      "disposed_at": rng.choice(["2026-01-01", "2026-02-15", "2026-06-30", "2026-12-31"]),
      "disposed_proceeds": 0 if kind == "scrap" else rng.choice([0, 0.42, 50_000, 125_000.55, 900_000]),
      "fiscal_period_id": CURRENT["id"],
    }
    if kind == "sale" and rng.random() < 0.95:
      given["vat_treatment"] = rng.choice(["standard_25", "standard_25", "exempt", "export", "reverse_charge"])
    if rng.random() < 0.8:
      given |= {"jamkning_original_input_vat": rng.choice([0, 49_999.99, 50_000, 100_000, 250_000.75])}
      given |= {"jamkning_original_deduction_percent": rng.choice([0, 33.33, 96, 100])}
    if kind == "business_transfer":
      given |= {"business_transfer_confirmed": rng.random() < 0.9, "adjustment_document_confirmed": rng.random() < 0.8}
    case: Row = {"asset": asset, "proceedsAccount": "1930", "input": given, "fiscalPeriod": CURRENT, "periods": PERIODS, "schedules": schedules}
    if rng.random() < 0.1:
      # A caller without the periods' end dates: only the bare total is known.
      case["periods"] = [{"id": p["id"], "period_start": p["period_start"]} for p in PERIODS]
    if components:
      case["componentSplits"] = splits
    yield [case]


def jamkning() -> Iterator[list[object]]:
  rng = random.Random("closing.api.04 jamkning")
  for _ in range(800):
    given: Row = {
      "acquisitionDate": rng.choice(["2016-05-01", "2021-12-31", "2023-01-01", "2025-06-30", "2026-01-01"]),
      "disposalDate": rng.choice(["2025-12-31", "2026-06-30", "2027-01-01"]),
      "originalInputVat": rng.choice([49_999.99, 50_000, 75_000.33, 100_000, 312_345.67]),
      "originalDeductionPercent": rng.choice([0, 4.99, 5, 33.33, 40, 95.01, 100, 120, -3]),
      "disposalType": rng.choice(["sale", "sale", "sale", "sale", "scrap", "business_transfer"]),
    }
    if rng.random() < 0.8:
      given["category"] = rng.choice(["equipment", "building", "land", "land_improvement", "machinery"])
    if rng.random() < 0.6:
      given["basAssetAccount"] = rng.choice(["1110", "1220", "1199", "11"])
    if rng.random() < 0.9:
      given["vatTreatment"] = rng.choice(["standard_25", "exempt", "export"])
    if rng.random() < 0.9:
      given["netProceeds"] = rng.choice([0, 40_000, 40_000.33, 1_000_000, -5])
    yield [given]


def main() -> None:
  recordings = {"disposalPlan": disposal_plan, "jamkning": jamkning}
  with tempfile.TemporaryDirectory() as tmp:
    for export, cases in recordings.items():
      inputs = Path(tmp) / f"{cases.__name__}.json"
      inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases()]}))
      out = OUT / f"{cases.__name__}.expected.json.gz"
      command = ["node", str(HERE / "run.mjs"), str(HERE / "closing_asset_disposal_oracle.ts"), export, str(inputs), "--out", str(out)]
      subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


if __name__ == "__main__":
  main()
