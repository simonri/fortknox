"""Record the closing.api.11 (part 2) fixtures from Accounted (PLAN §6.2): the plan of a nedskrivning or its reversal, the
split at the transition to K3, the fond för utvecklingsutgifter and the bostadsrättsförening's chapter 38 facts.

  docs/port/tools/parity/setup.sh                                        # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_closing_api11_adjustments.py  # writes five .expected.json.gz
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
  "immaterial": [("1012", "1019", "7810"), ("1070", "1079", "7817")],
  "building": [("1110", "1119", "7821"), ("1120", "1129", "7840")],
  "land": [("1130", "1118", "7820")],
  "equipment": [("1220", "1229", "7832")],
}
YEARS = range(2023, 2028)


def period(year: int, start: str | None = None, end: str | None = None) -> Row:
  span = {"period_start": start or f"{year}-01-01", "period_end": end or f"{year}-12-31"}
  return {"id": f"fp-{year}", **span, "is_closed": False, "locked_at": None}


CALENDAR = [period(year) for year in YEARS]
BROKEN = [
  period(2023, "2023-07-01", "2024-12-31"),
  period(2025, "2025-01-01", "2025-08-31"),
  period(2026, "2025-09-01", "2026-08-31"),
  period(2027, "2026-09-01", "2027-08-31"),
]


def component_row(rng: random.Random, index: int, acquired: str) -> Row:
  opening = rng.choice([0, 0, 1234.56])
  return {
    "id": f"c-{index}",
    "name": f"Del {index}",
    "cost": rng.choice([120_000.5, 199_999.99, 260_000, 1_000_000]),
    "useful_life_months": rng.choice([120, 300, 600, None]),
    "salvage_value": rng.choice([0, 0, 1000.01]),
    "acquisition_date": acquired,
    "depreciation_start_date": rng.choice([None, None, None, "2025-03-01"]),
    "opening_accumulated_depreciation": opening,
    "opening_depreciation_date": "2023-12-31" if opening else None,
    "derecognised_at": "2025-06-30" if index > 0 and rng.random() < 0.15 else None,
    "sort_order": index,
    "created_at": "2024-01-01T10:00:00+00:00",
  }


def adjustment_rows(rng: random.Random, keys: list[str | None], accumulated: str) -> list[Row]:
  rows: list[Row] = []
  written = (
    [(2024, "impairment")] * (rng.random() < 0.3) + [(2025, "impairment")] * (rng.random() < 0.5) + [(2025, "impairment_reversal")] * (rng.random() < 0.15)
  )
  written += [(2027, "impairment")] * (rng.random() < 0.03)
  for number, (year, kind) in enumerate(written):
    for key in keys:
      rows.append(
        {"id": f"v-{number}-{key}", "asset_id": "a-1", "component_id": key, "kind": kind, "adjustment_date": f"{year}-12-31"}
        | {"amount": rng.choice([1500.55, 20_000, 45_000.45]) if kind == "impairment" else 1000.1, "created_at": f"{year + 1}-01-{number + 10}T08:00:00+00:00"}
        | {"accumulated_account": rng.choice([accumulated, "1118"]), "journal_entry": {"status": rng.choice(["posted"] * 6 + ["reversed"])}}
      )
  return rows


def value_adjustment_plan() -> Iterator[list[object]]:
  rng = random.Random("closing.api.11 value adjustments")
  for index in range(2400):
    category = rng.choice(["building", "building", "building", "equipment", "immaterial", "land"])
    asset_account, accumulated, expense = rng.choice(ACCOUNTS[category])
    acquired = rng.choice(["2023-07-01", "2024-01-01", "2024-05-17", "2025-01-01", *(["2027-02-01"] if rng.random() < 0.1 else [])])
    split = category == "building" and rng.random() < 0.5
    components = [component_row(rng, n, acquired) for n in range(1 + index % 3)] if split else []
    keys: list[str | None] = [str(c["id"]) for c in components if rng.random() < 0.7] if split else [None]
    opening = rng.choice([0, 0, 0, 12_345.67]) if not split else 0
    periods = [dict(row) for row in rng.choice([CALENDAR, CALENDAR, BROKEN])]
    if rng.random() < 0.04:
      next(row for row in periods if row["id"] == "fp-2026")[rng.choice(["is_closed", "locked_at"])] = "2027-02-01T00:00:00Z"
    cost = rng.choice([200_000, 333_333.33, 1_000_000])
    asset: Row = {
      "id": "a-1",
      "name": "Fastighet",
      "category": category,
      "acquisition_date": acquired,
      "acquisition_cost": cost,
      "salvage_value": rng.choice([0, 0, 5000.5]),
      "useful_life_months": 0 if category == "land" else rng.choice([60, 120, 600]),
      "depreciation_start_date": rng.choice([None, None, None, "2025-02-01"]),
      "opening_accumulated_depreciation": opening,
      "opening_depreciation_date": "2023-12-31" if opening else None,
      "bas_asset_account": asset_account,
      "bas_accumulated_account": accumulated,
      "bas_expense_account": expense,
      "disposed_at": None,
      "k3_components": None,
      "components": components,
      "value_adjustments": adjustment_rows(rng, keys, f"{accumulated[:3]}8"),
    }
    schedules: list[Row] = []
    splits: list[Row] = []
    for row in periods:
      later = str(row["period_start"]) > "2026-01-02" and row["id"] == "fp-2027"
      if str(row["period_end"]) < acquired or (later and rng.random() < 0.96) or rng.random() < 0.03:
        continue
      charge = rng.choice([4000, 6666.67, 16_000])
      schedules.append(
        {"id": f"s-{row['id']}", "fiscal_period_id": row["id"], "planned_depreciation": charge, "journal_entry_id": rng.choice(["je"] * 40 + [None])}
      )
      splits += [{"schedule_id": f"s-{row['id']}", "component_id": c["id"], "amount": rng.choice([600, 2400.5, 8000])} for c in components]
    reversal = rng.random() < 0.45
    given: Row = {
      "kind": "impairment_reversal" if reversal else "impairment",
      "fiscal_period_id": rng.choice(["fp-2026"] * 40 + ["fp-none"]),
      "recoverable_amount": rng.choice([100_000, 850_000.75, 5_000_000]) if reversal else rng.choice([0, 50_000, 123_456.785, 900_000]),
      "reason": "Marknadsvärdet har fallit.",
    }
    yield [{"asset": asset, "input": given, "periods": periods, "schedules": schedules, "splits": splits}]


def transition_split() -> Iterator[list[object]]:
  rng = random.Random("closing.api.11 transition split")
  for _ in range(800):
    cost = rng.choice([1_000_000, 777_777.77, 250_000.5])
    carried = rng.choice([0, 120_000, 33_333.33, 99_999.99])
    left = round(cost - carried, 2)
    count = rng.choice([1, 2, 3, 4, 5])
    parts = [round(left * rng.random() / count, 2) for _ in range(count - 1)]
    parts.append(round(left - sum(parts), 2))
    if rng.random() < 0.15:
      parts[-1] = rng.choice([0, 1000, -5])
    components = [
      {"name": rng.choice(["Stomme", " Tak ", "Mark", " "]), "carrying_amount": part}
      | {"useful_life_months": rng.choice([1200, 480, 480, 480, None, 60 if rng.random() < 0.2 else 600])}
      | {"salvage_value": rng.choice([0, 0, 0, 0, 0, 0, 500.5, 2_000_000 if rng.random() < 0.3 else 0])}
      for part in parts
    ]
    start = rng.choice(["2016-01-01", "2020-07-15", "2025-12-31"])
    yield [{"cost": cost, "carried": carried, "depreciationStart": start, "transitionDate": rng.choice(["2026-01-01", "2026-05-01"])}, components]


def balance(account: str, opening: float, closing: float) -> Row:
  """Debits positive."""
  moved = round(closing - opening, 2)
  row: Row = {"account_number": account, "account_name": account, "account_class": int(account[0])}
  for name, amount in (("opening", opening), ("period", moved), ("closing", closing)):
    row |= {f"{name}_debit": max(amount, 0), f"{name}_credit": max(-amount, 0)}
  return row


def development_fund() -> Iterator[list[object]]:
  rng = random.Random("closing.api.11 development fund")
  for _ in range(1500):
    year: Row = {"id": "fy", "name": "2026", "period_start": "2026-01-01", "period_end": "2026-12-31"}
    assets: list[Row] = []
    at_open: Row = {}
    at_close: Row = {}
    opening_total = closing_total = capitalised = own_open = own_close = 0.0
    for n in range(rng.choice([0, 1, 1, 2, 3])):
      acquired = rng.choice(["2024-03-01", "2025-12-31", "2026-01-01", "2026-06-30"])
      cost = rng.choice([100_000, 240_000.5, 99_999.99])
      disposed = rng.choice([None] * 8 + ["2026-05-31", "2026-12-31", "2025-06-30"])
      own = rng.random() < 0.94
      parts = [
        {
          "id": f"c-{n}-{i}",
          "name": f"Del {i}",
          "cost": cost / 2,
          "acquisition_date": day,
          "derecognised_at": None,
          "sort_order": i,
          "created_at": "2024-01-01T10:00:00+00:00",
          "useful_life_months": 60,
        }
        for i, day in enumerate([acquired, "2026-08-01"])
      ]
      account = rng.choice(["1010", "1010", "1012", "1090"])
      asset: Row = {"id": f"a-{n}", "name": f"Plattform {n}", "category": "immaterial", "acquisition_date": acquired, "acquisition_cost": cost}
      asset |= {"bas_asset_account": account, "disposed_at": disposed, "own_development": own and account != "1090", "k3_components": None}
      asset |= {"components": parts if rng.random() < 0.2 else [], "value_adjustments": [], "salvage_value": 0, "useful_life_months": 60}
      assets.append(asset)
      before = acquired < "2026-01-01" and not (disposed and disposed < "2026-01-01")
      after = not disposed
      carried_open = round(cost * rng.choice([1, 0.8, 0.333]), 2) if before else 0.0
      carried_close = round((carried_open or cost) * rng.choice([1, 0.8, 1.05]), 2) if after else 0.0
      at_open[f"a-{n}"], at_close[f"a-{n}"] = carried_open, carried_close
      if account == "1090":
        continue
      opening_total, closing_total = opening_total + carried_open, closing_total + carried_close
      own_open, own_close = own_open + carried_open, own_close + carried_close
      bought = cost / 2 * sum(day >= "2026-01-01" for day in (acquired, "2026-08-01")) if asset["components"] else cost * (acquired >= "2026-01-01")
      capitalised += 0 if disposed == "2025-06-30" else bought
    fund = rng.choice([own_open, own_open, own_open, 0, own_open + 50_000.25, 400_000])
    due_transfer = capitalised + max(0, own_open - fund) - (own_open + capitalised - own_close)
    transfer = rng.choice([0, 0, 0, due_transfer, 1234.5])
    ledger = closing_total + rng.choice([0] * 12 + [4_447_558.33])
    rows = [balance("1010", round(opening_total, 2), round(ledger, 2)), balance("2089", -round(fund, 2), -round(fund + transfer, 2)), balance("1930", 5, 10)]
    yield [
      {"period": year, "form": rng.choice(["aktiebolag"] * 12 + ["ekonomisk_forening", "enskild_firma"]), "framework": rng.choice(["k3"] * 20 + ["k2"])}
      | {"model": rng.choice(["capitalise"] * 14 + ["expense", None]), "assets": assets, "trial_balance": rows}
      | {"carrying": {"2025-12-31": at_open, "2026-12-31": at_close}}
      | {
        "due": rng.choice(
          [[]] * 12
          + [
            [{"asset": {"bas_asset_account": "1010"}, "existingJournalEntryId": None}],
            [{"asset": {"bas_asset_account": "1220"}, "existingJournalEntryId": None}],
          ]
        )
      }
    ]


def brf_key_ratios() -> Iterator[list[object]]:
  rng = random.Random("closing.api.11 brf key ratios")
  amounts = [0, 250_000, 1_234_567.89, 7_750_000, -45_000.5]
  accounts = [
    "3010",
    "3020",
    "3990",
    "4610",
    "4620",
    "4630",
    "5170",
    "7820",
    "7970",
    "8410",
    "8910",
    "8999",
    "2351",
    "2391",
    "2394",
    "2397",
    "2417",
    "2440",
    "2840",
    "1930",
  ]
  for _ in range(400):
    years = [
      {"period_end": f"{year}-12-31", "energikostnader": {kind: rng.choice(amounts) for kind in ("varme", "el", "vatten")}}
      | {
        name: rng.choice(amounts)
        for name in ("arsavgifter", "rorelseintakter", "rantebarande_skulder", "arets_resultat", "avskrivningar", "utrangeringar", "planerat_underhall")
      }
      | {"ej_normal_verksamhet": {"intakter": rng.choice(amounts), "kostnader": rng.choice(amounts)}}
      | {"kvm_bostadsratt": rng.choice([0, 11_200, 1234.5, 12_000.255, 1234.565]), "kvm_hyresratt": rng.choice([0, 300, 2300.25, 500.5])}
      for year in rng.sample(range(2020, 2027), rng.randrange(0, 7))
    ]
    rows = [balance(account, 0, rng.choice([-1, 1]) * rng.choice(amounts)) for account in accounts if rng.random() < 0.8]
    mapping: Row = {"arsavgifter": ["301"], "energi": {"varme": ["4610"], "el": ["4620"], "vatten": rng.choice([[], ["4630"]])}}
    mapping |= {"planerat_underhall": ["517"], "utrangeringar": rng.choice([[], ["797"]])}
    if rng.random() < 0.3:
      mapping["rantebarande_skulder"] = ["239"]
    yield [years, rows, mapping]
  # The areas and the energy costs divide unrounded: a third decimal moves the ratio.
  loss = {"arets_resultat": -45_000.5, "avskrivningar": 7_750_000, "utrangeringar": 0, "planerat_underhall": 250_000}
  for bostadsratt, hyresratt, varme in [(12_000.255, 500.5, 1_234_567.89), (1234.565, 0, 1_234_567.89), (0.5, 0, 0.333)]:
    year = {
      "period_end": "2026-12-31",
      "arsavgifter": 7_750_000,
      "rorelseintakter": 7_750_000,
      "rantebarande_skulder": 100_000_000,
      "energikostnader": {"varme": varme, "el": 0, "vatten": 0},
      "ej_normal_verksamhet": {"intakter": 0, "kostnader": 0},
      "kvm_bostadsratt": bostadsratt,
      "kvm_hyresratt": hyresratt,
    }
    yield [[year | loss], [], mapping]


def brf_facts() -> Iterator[list[object]]:
  rng = random.Random("closing.api.11 brf chapter 38")
  text = [None, "", "  ", "Värme och vatten ingår."]
  for _ in range(400):
    kinds = [{"slag": f"Slag {n}", "belopp": rng.choice([3_800_000, 200_000.1, 0.2])} for n in range(rng.randrange(0, 4))]
    total = round(sum(kind["belopp"] for kind in kinds), 2)
    yield [
      {
        "privatbostadsforetag": rng.choice([True, False, None]),
        "markinnehav": rng.choice(["aganderatt", "tomtratt", None]),
        "tomtratt": rng.choice([None, {"tidigast_uppsagning": rng.choice([None, "2041-03-31"]), "avgaldsperiod_slut": rng.choice(["", "2031-03-31"])}]),
        "samfallighet": rng.choice([None, {"har_del": rng.random() < 0.5, "forvaltar": rng.choice(text)}]),
        "underhallsplan": rng.choice([None, {"aktuell": True, "teknisk_enligt_brl": False}]),
        "nyckeltal_ej_representativa": None,
        "energi_ej_i_arsavgift": {kind: rng.random() < 0.5 for kind in ("varme", "el", "vatten")},
        "forlust_finansiering": rng.choice(text),
        "nettoomsattning": kinds,
        "arsavgift_innehall": rng.choice(text),
      },
      {"arets_resultat": rng.choice([-1, 0, 120_000]), "nettoomsattning": rng.choice([total, total, total + 1])},
    ]


def main() -> None:
  recordings = {
    "valueAdjustmentPlan": value_adjustment_plan,
    "transitionSplit": transition_split,
    "developmentFund": development_fund,
    "brfKeyRatios": brf_key_ratios,
    "brfFacts": brf_facts,
  }
  with tempfile.TemporaryDirectory() as tmp:
    for export, cases in recordings.items():
      inputs = Path(tmp) / f"{cases.__name__}.json"
      inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases()]}))
      out = OUT / f"{cases.__name__}.expected.json.gz"
      command = ["node", str(HERE / "run.mjs"), str(HERE / "closing_value_adjustments_oracle.ts"), export, str(inputs), "--out", str(out)]
      subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


if __name__ == "__main__":
  main()
