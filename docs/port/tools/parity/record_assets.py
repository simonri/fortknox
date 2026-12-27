"""Re-record the assets module's parity fixtures (assets.api.01, assets.api.02, assets.delta.01) from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                      # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_assets.py   # writes the *.expected.json.gz files

| Fixture                                  | TS (parity:assets_oracle.ts)                       | Python                                     |
| ---------------------------------------- | -------------------------------------------------- | ------------------------------------------ |
| assets/owner_values.expected.json.gz     | ownerValues (the register's constants)             | api.closing.asset_api and asset_register   |
| assets/errors.expected.json.gz           | assetErrors (the error classes)                    | api.closing.asset_register                 |
| assets/schemas.expected.json.gz          | schemaIssues (Create/Update/DisposeAssetSchema)    | api.closing.asset_api                      |
| assets/rules.expected.json.gz            | rule (the pure rules the route tests run for real) | api.closing.asset_register and its rules   |
| assets/door_schemas.expected.json.gz     | schemaIssues (the subroutes' schemas)              | api.closing.asset_*                        |
| assets/door_errors.expected.json.gz      | doorErrors (the subroutes' error classes)          | api.closing.asset_*                        |
| assets/preview_views.expected.json.gz    | previewView (the two dry_run views)                | api.closing.asset_api                      |

The inputs are hand-picked plus seeded variants, so a re-record against the same Accounted commit reproduces the files
byte for byte. Opening-depreciation dates stay far from today (<= 2025 or 2999), so the schema cases do not age.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
ASSETS = HERE.parents[3] / "services/api/src/api/tests/parity/assets"
SEED = 20261119

CATEGORIES = ["immaterial", "building", "land", "land_improvement", "machinery", "equipment", "vehicle", "computer", "other_tangible"]
ACCOUNTS = ["1010", "1019", "1030", "1039", "1090", "1099", "1081", "1110", "1119", "1150", "1159", "1210", "1219", "1220", "1229", "1224", "1226",
            "1240", "1249", "1269", "1270", "1280", "1290", "1299", "1370", "1930", "2240", "7810", "7819", "7821", "7831", "7832", "7839", "7840",
            "123", "12345", "abcd", ""]  # fmt: skip
ENTITY_TYPES = [None, "enskild_firma", "aktiebolag", "ideell_forening", "ekonomisk_forening"]
OPENING_DATES = ["2020-12-31", "2021-12-31", "2022-01-01", "2024-12-31", "2025-06-30", "2999-12-31", "2024-13-45", "20241231", None]
COMPONENT_IDS = ["11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"]
COMPONENT_DATES = ["2019-01-01", "2022-01-01", "2023-05-31", "2024-12-31", "2022-1-1", None]
ACQUISITION_TYPES = ["purchase", "business_acquisition", "merger", "reclassification", "gift"]
AMOUNTS = [0, 0.004, 0.5, 1, 1.005, 99.99, 1000, 10_000, 59_999.995, 60_000.5, 99_999.99, 100_000, 100_000.01, 100_001, -1, -0.01]


def _components(rng: random.Random, total: float) -> list[dict[str, object]]:
  n = rng.choice([0, 1, 2, 3])
  out: list[dict[str, object]] = []
  remaining = total
  for i in range(n):
    cost = remaining if i == n - 1 else round(rng.uniform(0, remaining), 2)
    remaining -= cost
    component: dict[str, object] = {
      "name": rng.choice(["Stomme", "Tak", " ", "", "Ventilation"]),
      "cost": rng.choice([cost, cost, cost + rng.choice([0.5, 1, 1.5, 2, -3]), 0, -5]),
    }
    component["useful_life_months"] = rng.choice([60, 600, 240, 0, 12.5, -1])
    if rng.random() < 0.1:
      component["useful_life_months"] = None
    if rng.random() < 0.2:
      component["component_id"] = rng.choice(COMPONENT_IDS)
    if rng.random() < 0.3:
      component["acquisition_date"] = rng.choice(COMPONENT_DATES)
    if rng.random() < 0.3:
      component["depreciation_start_date"] = rng.choice(COMPONENT_DATES)
    if rng.random() < 0.4:
      component["opening_accumulated_depreciation"] = rng.choice([0, 10, cost, cost + 1, -1, 0.004])
      if rng.random() < 0.8:
        component["opening_depreciation_date"] = rng.choice(COMPONENT_DATES)
    if rng.random() < 0.4:
      component["salvage_value"] = rng.choice([0, 10, cost, cost + 1, -1])
    out.append(component)
  return out


def create_bodies(rng: random.Random) -> list[dict[str, object]]:
  base: dict[str, object] = {"name": "Maskin", "category": "machinery", "acquisition_date": "2022-01-01", "acquisition_cost": 100_000, "useful_life_months": 60}
  out: list[dict[str, object]] = [
    base,
    {**base, "depreciation_method": "linear"},
    {**base, "depreciation_method": "declining_balance_30"},
    {**base, "restvarde_target": None},
    {**base, "restvarde_target": 5},
    {**base, "acquisition_cost": 0},
    {**base, "acquisition_cost": "100"},
    {**base, "useful_life_months": 12.5},
    {**base, "name": ""},
    {**base, "category": "boat"},
    {**base, "acquisition_date": "2022-1-1"},
    {**base, "opening_accumulated_depreciation": 60_000.5, "opening_depreciation_date": "2024-12-31"},
    {**base, "opening_accumulated_depreciation": 100_000.01, "opening_depreciation_date": "2024-12-31"},
    {**base, "opening_accumulated_depreciation": -1, "opening_depreciation_date": "2024-12-31"},
    {**base, "opening_accumulated_depreciation": 10_000},
    {**base, "opening_accumulated_depreciation": 10_000, "opening_depreciation_date": "2999-12-31"},
    {**base, "opening_accumulated_depreciation": 10_000, "opening_depreciation_date": "2021-12-31"},
    {**base, "opening_accumulated_depreciation": 100_000, "opening_depreciation_date": "2024-12-31"},
    {
      **base,
      "opening_accumulated_depreciation": 10_000,
      "opening_depreciation_date": "2024-12-31",
      "k3_components": [{"name": "Stomme", "cost": 100_000, "useful_life_months": 60}],
    },
    {**base, "salvage_value": 10_000, "opening_accumulated_depreciation": 90_000.01, "opening_depreciation_date": "2024-12-31"},
    {**base, "k3_components": []},
    {**base, "k3_components": None},
    {**base, "k3_components": [{"name": "Stomme", "cost": 90_000, "useful_life_months": 600}, {"name": "Tak", "cost": 30_000, "useful_life_months": 240}]},
    {**base, "bas_asset_account": "1210", "bas_accumulated_account": "1210"},
    {**base, "bas_asset_account": "1220", "bas_accumulated_account": "1229", "bas_expense_account": "7810"},
    {**base, "category": "immaterial", "bas_asset_account": "1010", "bas_accumulated_account": "1039"},
    {**base, "useful_life_months": 0},
    {**base, "category": "land", "useful_life_months": 0},
    {**base, "category": "land"},
    {**base, "category": "land", "useful_life_months": 0, "salvage_value": 1},
    {**base, "category": "land", "useful_life_months": 0, "depreciation_start_date": "2022-02-01"},
    {**base, "category": "land", "useful_life_months": 0, "k3_components": [{"name": "Mark", "cost": 100_000, "useful_life_months": None}]},
    {**base, "depreciation_start_date": "2021-12-31"},
    {**base, "depreciation_start_date": "2022-02-01"},
    {**base, "depreciation_start_date": None},
    {**base, "internally_generated": True},
    {**base, "category": "immaterial", "internally_generated": True},
    {
      **base,
      "opening_accumulated_depreciation": 90_000.01,
      "opening_depreciation_date": "2024-12-31",
      "k3_components": [{"name": "Stomme", "cost": 100_000, "useful_life_months": 60, "salvage_value": 10_000}],
    },
  ]
  for _ in range(400):
    body: dict[str, object] = {
      "name": rng.choice(["Maskin", "Bil", "", " "]),
      "category": rng.choice(CATEGORIES + ["boat"]),
      "acquisition_date": rng.choice(["2022-01-01", "2020-06-15", "2025-12-31", "2022-1-1"]),
      "acquisition_cost": rng.choice([100_000, 50_000, 12_345.67, 1, 0, -1]),
      "useful_life_months": rng.choice([60, 36, 1, 0, 12.5]),
    }
    if rng.random() < 0.3:
      body["salvage_value"] = rng.choice([0, 1000, 10_000, -1])
    for key in ("bas_asset_account", "bas_accumulated_account", "bas_expense_account"):
      if rng.random() < 0.4:
        body[key] = rng.choice(ACCOUNTS)
    if rng.random() < 0.5:
      body["opening_accumulated_depreciation"] = rng.choice(AMOUNTS)
      date = rng.choice(OPENING_DATES)
      if date is not None or rng.random() < 0.5:
        body["opening_depreciation_date"] = date
    if rng.random() < 0.3:
      body["k3_components"] = _components(rng, float(body["acquisition_cost"]))  # type: ignore[arg-type]
    if rng.random() < 0.1:
      body["depreciation_method"] = rng.choice(["linear", "declining_balance_20"])
    if rng.random() < 0.2:
      body["acquisition_type"] = rng.choice(ACQUISITION_TYPES)
    if rng.random() < 0.2:
      body["depreciation_start_date"] = rng.choice(COMPONENT_DATES)
    if rng.random() < 0.1:
      body["internally_generated"] = rng.choice([True, False, "ja"])
    out.append(body)
  return out


def update_bodies(rng: random.Random) -> list[dict[str, object]]:
  out: list[dict[str, object]] = [
    {},
    {"name": "Nytt namn"},
    {"name": ""},
    {"notes": None},
    {"depreciation_method": "declining_balance_30"},
    {"acquisition_cost": -5},
    {"opening_accumulated_depreciation": -5},
    {"opening_accumulated_depreciation": 40_000, "opening_depreciation_date": "2024-12-31"},
    {"opening_depreciation_date": None},
    {"k3_components": None},
    {"k3_components": [{"name": "Stomme", "cost": 100_000, "useful_life_months": 600}]},
    {"category": "immaterial"},
    {"bas_asset_account": "1370"},
    {"restvarde_target": None},
    {"own_development": True},
    {"own_development": "ja"},
  ]
  keys = [
    "name",
    "notes",
    "category",
    "acquisition_date",
    "acquisition_cost",
    "salvage_value",
    "useful_life_months",
    "acquisition_type",
    "depreciation_start_date",
    "own_development",
    "bas_asset_account",
    "opening_accumulated_depreciation",
    "opening_depreciation_date",
  ]
  values: dict[str, list[object]] = {
    "name": ["A", "", 5],
    "notes": ["x", None, 3],
    "category": CATEGORIES + ["boat"],
    "acquisition_date": ["2022-01-01", "2022-1-1", None],
    "acquisition_cost": [1, 0, -1, 100_000.5, "1"],
    "salvage_value": [0, -1, 10.5],
    "useful_life_months": [1, 0, 1.5, 60, -1],
    "acquisition_type": list(ACQUISITION_TYPES),
    "depreciation_start_date": list(COMPONENT_DATES),
    "own_development": [True, False, "ja"],
    "bas_asset_account": ACCOUNTS,
    "opening_accumulated_depreciation": AMOUNTS,
    "opening_depreciation_date": OPENING_DATES,
  }
  for _ in range(200):
    out.append({k: rng.choice(values[k]) for k in rng.sample(keys, rng.randint(1, 4))})
  return out


def dispose_bodies(rng: random.Random) -> list[dict[str, object]]:
  base: dict[str, object] = {
    "disposal_type": "sale",
    "disposed_at": "2026-06-30",
    "disposed_proceeds": 125_000,
    "proceeds_account": "1930",
    "fiscal_period_id": "11111111-1111-4111-8111-111111111111",
    "vat_treatment": "standard_25",
  }
  out: list[dict[str, object]] = [base, {k: v for k, v in base.items() if k != "vat_treatment"} | {"disposal_type": "scrap", "disposed_proceeds": 100}]
  for _ in range(300):
    body: dict[str, object] = {
      "disposal_type": rng.choice(["sale", "scrap", "business_transfer", "gift"]),
      "disposed_at": rng.choice(["2026-06-30", "2026-6-30"]),
      "disposed_proceeds": rng.choice([0, 0.01, 125_000, -1]),
      "fiscal_period_id": rng.choice(["11111111-1111-4111-8111-111111111111", "not-a-uuid"]),
    }
    if rng.random() < 0.5:
      body["proceeds_account"] = rng.choice(["1930", "193", "abcd"])
    if rng.random() < 0.5:
      body["vat_treatment"] = rng.choice(["standard_25", "reverse_charge", "export", "exempt", "reduced_12"])
    if rng.random() < 0.3:
      body["jamkning_original_input_vat"] = rng.choice([0, 25_000, -1])
    if rng.random() < 0.3:
      body["jamkning_original_deduction_percent"] = rng.choice([0, 50, 100, 101, -1])
    for key in ("business_transfer_confirmed", "adjustment_document_confirmed"):
      if rng.random() < 0.2:
        body[key] = rng.choice([True, False, "yes"])
    out.append(body)
  return out


def rule_cases(rng: random.Random) -> list[list[object]]:
  out: list[list[object]] = []
  for account in ACCOUNTS:
    for rng_range in (["1210", "1219"], ["1010", "1099"], ["1210", "1269"]):
      out.append(["inBasRange", account, rng_range])
  for category in CATEGORIES:
    for framework in ("k2", "k3", None):
      for own in (False, True):
        out.append(["defaultAccountsForCategory", category, framework, own])
  for disposed in (None, "2026-06-30", ""):
    for je in (None, "je-1"):
      for posted in (True, False):
        out.append(["assetDeleteBlockReason", {"disposed_at": disposed, "disposal_journal_entry_id": je}, posted])
  out.append(["assetDeleteBlockReason", {"components": [{"derecognition_journal_entry_id": "je-1"}]}, False])
  out.append(["assetDeleteBlockReason", {"components": [{"derecognition_journal_entry_id": None}], "value_adjustments": []}, False])
  out.append(["assetDeleteBlockReason", {"value_adjustments": [{"id": "v-1"}]}, False])
  for category in ("land", "machinery"):
    for extra in (
      {},
      {"salvage_value": 1},
      {"salvage_value": 0, "opening_accumulated_depreciation": "0"},
      {"opening_accumulated_depreciation": 5},
      {"depreciation_start_date": "2022-02-01"},
      {"k3_components": []},
      {"k3_components": [{}]},
    ):
      out.append(["landRowValid", {"category": category, **extra}])
  out.append(["validateComponents", {"acquisition_cost": 100_000, "k3_components": None}])
  out.append(["validateComponents", {"acquisition_cost": 100_000, "k3_components": []}])
  out.append(["validateComponents", {"acquisition_cost": 100_000, "k3_components": "x"}])
  for _ in range(300):
    total = rng.choice([100_000, 120_000, 12_345.67, 0.1 + 0.2])
    asset: dict[str, object] = {
      "acquisition_cost": total,
      "k3_components": _components(rng, total) or [{"name": "A", "cost": total, "useful_life_months": 1}],
    }
    if rng.random() < 0.7:
      asset["acquisition_date"] = "2022-01-01"
    out.append(["validateComponents", asset])
  for _ in range(400):
    value: dict[str, object] = {"acquisition_cost": rng.choice([100_000, 0.3, 50_000.5]), "acquisition_date": rng.choice(["2022-01-01", "2024-12-31"])}
    if rng.random() < 0.5:
      value["salvage_value"] = rng.choice([None, 0, 10_000, 0.1])
    if rng.random() < 0.8:
      value["opening_accumulated_depreciation"] = rng.choice(AMOUNTS + [None])
    if rng.random() < 0.8:
      value["opening_depreciation_date"] = rng.choice(OPENING_DATES + [""])
    if rng.random() < 0.3:
      value["k3_components"] = rng.choice([None, [], [{"name": "A", "cost": 1, "useful_life_months": 1}],
        [{"name": "A", "cost": 60_000.5, "useful_life_months": 1, "salvage_value": 0.5}, {"name": "Mark", "cost": 5, "useful_life_months": None}]])
    out.append(["validateOpeningDepreciation", value, rng.choice(["2025-06-30", "2024-12-31", "2026-11-19"])])
  for entity in ENTITY_TYPES:
    for accounts in (["1010", "1039"], ["1030", "1019"], ["1370"], ["2240"], ["1030", "1039"], [None, "1081"], ["", "9999"], []):
      out.append(["k2Guard", accounts, entity])
  return out


DOOR_VALUES: dict[str, dict[str, list[object]]] = {
  "AddComponentSchema": {
    "name": ["Hiss", "", " ", 5],
    "cost": [50_000, 0, -1, 0.01, "1"],
    "useful_life_months": [300, None, 0, 2.5, -1],
    "salvage_value": [0, 1000, 50_001, -1],
    "acquisition_date": list(COMPONENT_DATES),
    "depreciation_start_date": list(COMPONENT_DATES),
    "opening_accumulated_depreciation": [0, 10, 60_000, -1],
    "opening_depreciation_date": list(COMPONENT_DATES),
    "component_id": list(COMPONENT_IDS),
  },
  "ValueAdjustmentSchema": {
    "kind": ["impairment", "impairment_reversal", "revaluation"],
    "fiscal_period_id": [COMPONENT_IDS[0], "x"],
    "recoverable_amount": [0, 600_000.5, -1, "1", None],
    "reason": ["Marknadsvärdet", "  ", "", " ok ", "x" * 2000, "x" * 2001],
  },
  "TaxPlanSchema": {
    "tax_depreciation_rate": [2, 0, 100, 100.5, 0.01, None, "2"],
    "tax_depreciation_from": ["2020-01-01", "2020-1-1", None],
    "tax_primary_allowance": [True, False, "ja", None],
    "extra": [True],
  },
  "AssetIdentificationSchema": {
    "fastighetsbeteckning": ["Sörby 1:2", " Sörby ", "", "x" * 120, "x" * 121, None, 5],
    "taxeringsvarde": [0, 1_000_000.55, -1, 100_000_000_000, 100_000_000_001, None],
    "registration_number": ["abc123", " ABC123 ", "", "x" * 21, None],
    "employee_benefit_id": [COMPONENT_IDS[1], "x", None],
    "acquisition_cost": [1],
  },
}  # fmt: skip


def door_schema_cases(rng: random.Random) -> list[list[object]]:
  def pick(values: dict[str, list[object]], keep: float) -> dict[str, object]:
    # The first value is always valid: weighted, so most bodies fail in few places.
    return {k: v[0] if rng.random() < 0.6 else rng.choice(v) for k, v in values.items() if rng.random() < keep}

  component = DOOR_VALUES["AddComponentSchema"]
  out: list[list[object]] = [[name, json.dumps(raw)] for name in (*DOOR_VALUES, "UpdateComponentSchema", "ReplaceComponentSchema", "TransitionSplitSchema")
                             for raw in ({}, None, [])]  # fmt: skip
  for name, values in DOOR_VALUES.items():
    out += [[name, json.dumps({"name": "Hiss", "cost": 50_000, "useful_life_months": 300} | pick(values, 0.5) if name == "AddComponentSchema" else pick(values, 0.8))]
            for _ in range(120)]  # fmt: skip
  out += [["UpdateComponentSchema", json.dumps(pick(component, 0.3))] for _ in range(120)]
  for _ in range(80):
    body = pick({"replaced_at": ["2026-06-30", "2026-6-30"], "fiscal_period_id": [COMPONENT_IDS[0], "x"]}, 0.95)
    if rng.random() < 0.8:
      body["new_component"] = rng.choice([None, pick(component, 0.8), pick(component, 0.95)])
    out.append(["ReplaceComponentSchema", json.dumps(body)])
  split = {
    "name": ["Stomme", " Tak ", " ", "x" * 201],
    "carrying_amount": [600_000, 0, -1, 1_000_000_000_001],
    "useful_life_months": [480, None, 1200, 1201, 0, 1.5],
    "salvage_value": [0, 5.5, -1],
    "extra": [1],
  }  # fmt: skip
  for _ in range(80):
    rows = [pick({k: v for k, v in split.items() if k != "extra" or rng.random() < 0.1}, 0.95) for _ in range(rng.choice([0, 1, 2, 3, 21]))]
    out.append(["TransitionSplitSchema", json.dumps({"components": rows} | ({"extra": True} if rng.random() < 0.1 else {}))])
  return out


def preview_cases() -> list[list[object]]:
  lines: list[object] = [
    {"account_number": "7720", "debit_amount": 180_000.5, "credit_amount": 0, "line_description": "Nedskrivning"},
    {"account_number": "1118", "debit_amount": 0, "credit_amount": 180_000.5},
  ]
  plan = {"lines": lines, "componentName": "Tak", "cost": 200_000, "depreciationToDate": 1.5, "accumulatedCleared": 40_000, "carryingAmount": 160_000}
  adjustment = {
    "asset": {"name": "Kontorshus"},
    "fiscalPeriod": {"id": COMPONENT_IDS[0]},
    "kind": "impairment",
    "adjustmentDate": "2026-12-31",
    "recoverableAmount": 600_000,
    "carryingAmountBefore": 780_000.5,
    "amount": 180_000.5,
    "carryingAmountAfter": 600_000,
    "lines": lines,
  }
  new_component = {"name": "Nytt tak", "cost": 250_000, "useful_life_months": 360}
  return [
    *(["replacement", {"asset": {"name": "Hus"}, "fiscalPeriod": {"id": COMPONENT_IDS[0]}, "plan": {**plan, "newComponent": new}}] for new in (None, new_component)),
    ["value_adjustment", adjustment],
    ["value_adjustment", {**adjustment, "components": [{"component_id": COMPONENT_IDS[1], "name": "Tak", "amount": 180_000.5}], "lines": []}],
  ]


def record(export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  subprocess.run(["node", str(RUN), "parity:assets_oracle.ts", export, str(inputs), "--out", str(out), "--conditions", "react-server"], check=True)


def main() -> None:
  rng = random.Random(SEED)
  ASSETS.mkdir(exist_ok=True)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("ownerValues", [[]], ASSETS / "owner_values.expected.json.gz", t)
    record("assetErrors", [[]], ASSETS / "errors.expected.json.gz", t)
    schema_cases = (
      [["CreateAssetSchema", json.dumps(b)] for b in create_bodies(rng)]
      + [["UpdateAssetSchema", json.dumps(b)] for b in update_bodies(rng)]
      + [["DisposeAssetSchema", json.dumps(b)] for b in dispose_bodies(rng)]
    )
    record("schemaIssues", schema_cases, ASSETS / "schemas.expected.json.gz", t)
    record("rule", rule_cases(rng), ASSETS / "rules.expected.json.gz", t)
    record("schemaIssues", door_schema_cases(random.Random(SEED + 2)), ASSETS / "door_schemas.expected.json.gz", t)
    record("doorErrors", [[]], ASSETS / "door_errors.expected.json.gz", t)
    record("previewView", preview_cases(), ASSETS / "preview_views.expected.json.gz", t)


if __name__ == "__main__":
  main()
