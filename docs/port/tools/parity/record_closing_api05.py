"""Record the closing.api.05 (part 1) fixtures from Accounted (PLAN §6.2): NE-bilaga sida 2 of an enskild firma, the
disposition functions the preview and the commit share, and the whole bokslutsdispositioner proposal.

  docs/port/tools/parity/setup.sh                              # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_closing_api05.py       # writes ef_*.expected.json.gz and dispositions*.expected.json.gz
"""

import json
import os
import random
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/closing"

type Row = dict[str, object]


def ore(rng: random.Random, top: int) -> float:
  return rng.randrange(top * 100) / 100


def signed(rng: random.Random, top: int) -> float:
  return ore(rng, top) * rng.choice([1, 1, 1, -1])


def amount(rng: random.Random, top: int) -> float | int:
  return rng.choice([0, rng.randrange(top), ore(rng, top), ore(rng, top // 100)])


EF_PERIODS = [
  ("2023-01-01", "2023-12-31"),
  ("2024-01-01", "2024-12-31"),
  ("2024-07-01", "2025-12-31"),
  ("2025-01-01", "2025-12-31"),
  ("2025-04-01", "2025-12-31"),
  ("2025-01-31", "2025-02-28"),
  ("2025-07-01", "2026-06-30"),
  ("2026-01-01", "2026-12-31"),
  ("2027-01-01", "2027-12-31"),
]


def ef_fonder(rng: random.Random) -> list[Row]:
  return [{"cohort_year": rng.randint(2016, 2027), "balance": rng.choice([0, ore(rng, 90_000), rng.randrange(90_000)])} for _ in range(rng.randint(0, 5))]


def ef_figures(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  for _ in range(2000):
    start, end = rng.choice(EF_PERIODS)
    offered: Row = {
      "kapitalunderlag": rng.choice([0, signed(rng, 2_000_000), signed(rng, 100_000), -500_000, 50_000, -50_000, 1_000_000]),
      "sparatFordelningsbelopp": amount(rng, 60_000),
      "pfondExistingFonder": ef_fonder(rng),
      "pfondDesiredAmount": amount(rng, 200_000),
      "expansionsfondKapitalunderlag": rng.choice([0, signed(rng, 900_000)]),
      "expansionsfondExistingBalance": amount(rng, 400_000),
      "expansionsfondDesiredChange": rng.choice([0, signed(rng, 400_000)]),
      "category": rng.choice(["full", "pensioner", "passive"]),
      "priorYearSchablonavdrag": amount(rng, 60_000),
      "priorYearActualCharged": amount(rng, 60_000),
    }
    inputs = {key: value for key, value in offered.items() if rng.random() < 0.55}
    adjustments = {"nonDeductibleExpenses": amount(rng, 9000), "nonTaxableIncome": amount(rng, 9000)}
    surplus = rng.choice([0, signed(rng, 900_000), signed(rng, 60_000), rng.randrange(900_000)])
    cases.append([surplus, {"period_start": start, "period_end": end}, inputs, adjustments])
  return cases


def voluntary(rng: random.Random) -> list[list[object]]:
  return [[ef_fonder(rng), rng.choice([2024, 2025, 2026]), rng.choice([0, ore(rng, 120_000), rng.randrange(120_000)])] for _ in range(800)]


def tax_adjustments(rng: random.Random) -> Row:
  items: list[Row] = []
  if rng.random() < 0.3:
    for account in rng.sample(["8010", "8210", "8213"], rng.randint(1, 2)):
      items.append(
        {"sourceKey": f"account:{account}", "accountNumber": account, "amount": amount(rng, 90_000), "included": rng.random() < 0.4, "needsConfirmation": True}
      )
    if rng.random() < 0.5:
      items.append({"sourceKey": "manual:non_taxable_income", "accountNumber": None, "amount": amount(rng, 90_000), "included": rng.random() < 0.8})
  snapshot: Row = {"items": items, "nonDeductibleExpenses": amount(rng, 20_000), "nonTaxableIncome": amount(rng, 20_000)}
  if rng.random() < 0.7:
    snapshot["deficitCarryforward"] = rng.choice([0, 0, ore(rng, 200_000)])
  return snapshot


YEARS = [2018, 2019, 2020, 2021, 2022, 2023, 2024, 2025, 2026]


def fond(rng: random.Random, year: int) -> Row:
  account = rng.choice(["2110", *(f"21{digit}{cohort % 10}" for cohort in range(year - 8, year + 1) for digit in (2, 3))])
  cohort = None if account < "2120" else next(c for c in range(year, year - 10, -1) if c % 10 == int(account[-1]))
  opening = rng.choice([0, ore(rng, 200_000), rng.randrange(200_000)])
  return {
    "account_number": account,
    "cohort_year": cohort,
    "opening_balance": opening,
    "balance": rng.choice([opening, opening, 0, round(opening / 2, 2), ore(rng, 200_000)]),
    "must_return_this_year": cohort is not None and cohort + 6 <= year,
  }


def dispositions(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  for _ in range(2500):
    year = rng.choice([2023, 2024, 2025, 2026] * 6 + [2019, 2028])
    fonder = list({f["account_number"]: f for f in (fond(rng, year) for _ in range(rng.randint(0, 4)))}.values())
    result = signed(rng, 2_000_000)
    state: Row = {
      "fiscalPeriodId": "p",
      "fiscalYear": year,
      "result": {"beforeDispositions": result, "beforeTax": round(result + signed(rng, 50_000), 2)},
      "taxAdjustments": tax_adjustments(rng),
      "bookedTax": 0,
      "existingFonder": fonder,
      "buildingTaxAdjustment": rng.choice([0, 0, rng.randint(-40_000, 40_000)]),
      "periodStart": f"{year}-01-01",
      "taxYears": [{"start": f"{y}-01-01", "end": f"{y}-12-31"} for y in range(2012, year + 1) if rng.random() < 0.9],
    }
    options: Row = {}
    if rng.random() < 0.4:
      accounts = [f["account_number"] for f in fonder] + ["2199"]
      options["returns"] = {str(account): amount(rng, 150_000) for account in accounts if rng.random() < 0.5}
    if rng.random() < 0.2:
      options["schablonintaktRate"] = rng.choice([0, 0.0196, 0.0255])
    if rng.random() < 0.5:
      options["desiredAmount"] = rng.choice([0, ore(rng, 500_000), rng.randrange(500_000)])
    cases.append([state, options, rng.choice([0, signed(rng, 100_000)])])
  return cases


def line(entry: str, day: str, account: str, credit: float, status: str = "posted") -> Row:
  return {
    "journal_entry_id": entry,
    "entry_date": day,
    "status": status,
    "fiscal_period_id": "p",
    "account_number": account,
    "debit_amount": -credit if credit < 0 else 0,
    "credit_amount": max(credit, 0),
  }


def proposed(kind: str, label: str, value: float) -> Row:
  return {"kind": kind, "label": label, "description": label, "amount": abs(value), "signedAmount": value, "lines": [], "warnings": []}


def proposals(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  forms = ["aktiebolag"] * 12 + ["ekonomisk_forening"] * 3 + ["enskild_firma", "ideell_forening"]
  for _ in range(2500):
    year = rng.choice([2023, 2024, 2025, 2026])
    profit = signed(rng, rng.choice([5_000, 50_000, 1_000_000]))
    balance = {"3001": profit, "8910": rng.choice([0, 0, 0, -ore(rng, 20_000), -rng.randrange(60_000)]), "8999": signed(rng, 9000)}
    if rng.random() < 0.4:
      balance |= {"5010": -ore(rng, 40_000), "8811": -amount(rng, 20_000), "8819": amount(rng, 20_000), "2512": 500, "8410": -ore(rng, 900)}
    ledger: list[Row] = []
    opening_entry = rng.choice([None, "ob"])
    for _ in range(rng.choice([0, 0, 1, 2, 3])):
      account = str(fond(rng, year)["account_number"])
      ledger.append(line("ob" if opening_entry else "old", f"{year}-01-01" if opening_entry else f"{year - 1}-12-31", account, ore(rng, 90_000)))
      if rng.random() < 0.3:
        ledger.append(line("move", f"{year}-06-30", account, signed(rng, 30_000), rng.choice(["posted", "reversed", "draft"])))
    if rng.random() < 0.15:
      ledger.append(line("new", f"{year}-12-31", f"212{year % 10}", ore(rng, 60_000)))
    if rng.random() < 0.3:
      ledger.append(line("pension", f"{year}-05-31", rng.choice(["7410", "7412"]), -ore(rng, 60_000)))
      if rng.random() < 0.3:
        ledger.append(line("slp", f"{year}-05-31", "7533", -ore(rng, 9_000)))
    change = signed(rng, 30_000)
    excess: Row = {"status": rng.choice(["ready", "not_applicable", "missing_data"]), "proposal": None, "currentPeriodChange": rng.choice([0, 0, change])}
    if rng.random() < 0.5 and change:
      excess = {"status": "ready", "proposal": proposed("overavskrivningar", "Förändring av överavskrivningar", change), "currentPeriodChange": 0}
    if rng.random() < 0.1:
      excess["warning"] = "överavskrivningar varnar"
    deferred: Row | None = None
    if rng.random() < 0.3:
      opening = rng.choice([0, signed(rng, 9000), rng.randrange(900)])
      deferred = {"proposal": proposed("uppskjuten_skatt_kap29", "Uppskjuten skatt", 120.0) if rng.random() < 0.5 else None}
      deferred["snapshot"] = {"opening": opening, "needsInputs": rng.random() < 0.5}
    fund: Row | None = None
    if rng.random() < 0.3:
      fund = {"proposal": proposed("fond_utvecklingsutgifter", "Fond", 75.5) if rng.random() < 0.5 else None, "warning": rng.choice([None, "fonden varnar"])}
    adjustments = tax_adjustments(rng)
    if rng.random() < 0.1:
      adjustments["lossRegister"] = {"opening": 1}
    periods = [
      {"id": f"y{y}", "name": str(y), "period_start": f"{y}-01-01", "period_end": f"{y}-12-31", "opening_balance_entry_id": None, "previous_period_id": None}
      for y in range(2014, year)
      if rng.random() < 0.9
    ]
    periods.append(
      {
        "id": "p",
        "name": f"Räkenskapsår {year}",
        "period_start": f"{year}-01-01",
        "period_end": f"{year}-12-31",
        "opening_balance_entry_id": opening_entry,
        "previous_period_id": None,
      }
    )
    cases.append(
      [
        {
          "entity_type": rng.choice(forms),
          "fiscal_periods": periods,
          "trial_balance": [
            {"account_number": a, "account_name": a, "closing_debit": -v if v < 0 else 0, "closing_credit": max(v, 0)} for a, v in balance.items()
          ],
          "income_statement": {"net_result": profit},
          "ledger": ledger,
          "adjustments": adjustments,
          "building_tax": {"net": rng.choice([0, 0, signed(rng, 20_000)])},
          "excess": excess,
          "deferred": deferred,
          "fund": fund,
          "prior_year_deficit": rng.choice([None, None, {"fiscalPeriodName": str(year - 1), "deficit": rng.randrange(1, 90_000)}]),
        }
      ]
    )
  return cases


def record(name: str, export: str, cases: Callable[[random.Random], list[list[object]]]) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / f"{name}.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases(random.Random(f"closing.api.05 {name}"))]}))
    command = ["node", str(HERE / "run.mjs"), str(HERE / "closing_dispositions_oracle.ts"), export, str(inputs)]
    command += ["--out", str(OUT / f"{name}.expected.json.gz"), "--conditions", "react-server"]
    subprocess.run(command, check=True, env={**os.environ, "TZ": "UTC"})


def main() -> None:
  record("ef_figures", "figures", ef_figures)
  record("ef_voluntary_ateforing", "voluntary", voluntary)
  record("dispositions", "dispositions", dispositions)
  record("dispositions_proposal", "proposal", proposals)


if __name__ == "__main__":
  main()
