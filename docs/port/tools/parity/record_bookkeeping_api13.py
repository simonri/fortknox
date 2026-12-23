"""Re-record the parity pins of the owner-module values bookkeeping.api.13 copied (RULINGS 1).

  docs/port/tools/parity/setup.sh                              # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_api13.py   # writes the *.expected.json.gz files

Covers, through bookkeeping_api13_oracle.ts: safeParse of the closing and agent request schemas the chunk's routes read
(every key at one value of each JSON type, seeded near-miss bodies, and a valid body per schema with every one-leaf
mutation of it), replanChangesSomething, rosterFromRoles, and the constants and refusals beside the schemas. The inputs
are seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from record_bookkeeping_invoice_lines import record
from record_platform_schemas import issue_cases, near_valid_cases

ORACLE = "parity:bookkeeping_api13_oracle.ts"
SEED = 20261223
UUID = "11111111-1111-4111-8111-111111111111"

BASES: dict[str, list[object]] = {
  "BankIdStockCountSchema": [{"signer_name": " Anna ", "email": "a@b.se"}, {"signer_name": "Anna"}],
  "BookContractRevenueSchema": [{"fiscal_period_id": UUID}],
  "BookFinanceLeaseYearSchema": [{"fiscal_period_id": UUID}],
  "ContractRevenueSettingsSchema": [{"method": "successiv", "revenue_account": "3010"}, {"method": "fardigstallande", "revenue_account": "3800"}],
  "ContractSchema": [
    {"name": "Bro", "kind": "fast_pris", "figures_as_of": "2026-12-31", "contract_value": 100.5, "expected_total_cost": 80},
    {
      "name": " Bro ", "kind": "lopande_rakning", "figures_as_of": "2026-12-31", "contract_value": 100, "expected_total_cost": 80, "costs_to_date": 1,
      "billed_to_date": 2, "retained_amounts": 3, "reliable_outcome": False, "grade_method": "fysisk", "stated_grade": 0.5, "reimbursable_costs": 4,
      "value_worked": 5, "substantially_complete": True,
    },
  ],
  "CreateFinanceLeaseSchema": [
    {
      "name": "Truck", "start_date": "2026-01-01", "fair_value": 100000, "payment": 2000.5, "number_of_payments": 36, "periods_per_year": 12,
      "payments_in_advance": True, "annual_rate_percent": 4.5, "useful_life_months": 60, "asset_account": "1227",
      "accumulated_depreciation_account": "1229", "liability_account": "2399", "lease_cost_account": "5220",
    },
    {
      "name": "Truck", "start_date": "2026-01-01", "fair_value": 100000, "payment": 2000, "number_of_payments": 36, "periods_per_year": 4,
      "payments_in_advance": False, "guaranteed_residual": 10, "annual_rate_percent": 0, "direct_costs": 500, "useful_life_months": 60,
      "ownership_transfers": True, "asset_account": "1227", "accumulated_depreciation_account": "1229", "liability_account": "2399",
      "lease_cost_account": "5220", "interest_account": "8410", "accrued_interest_account": "2961", "depreciation_account": "7832",
      "direct_cost_account": "6550",
    },
  ],
  "DeferredTaxAssessmentSchema": [
    {
      "loss_recognised": True, "loss_reason": " Ny kund ",
      "manual_items": [{"label": "Avsättning", "nature": "asset", "carrying_amount": -100, "tax_value": 0.5}],
    },
    {"loss_recognised": False, "manual_items": []},
  ],
  "ForenklatArsbokslutInputsUpdateSchema": [
    {"eligibility_confirmed": True, "notes": "Not 1", "signatories": [{"name": " Anna ", "role": "ordförande"}]},
    {"notes": None},
  ],
  "K3TransitionPostingSchema": [
    {
      "adjustments": [{"account_number": "1220", "amount": -10.5, "description": "Justering"}],
      "loss_carryforward": {"deficit": 1000, "reason": "Överskott väntas"},
      "manual_items": [{"label": "Avsättning", "nature": "liability", "carrying_amount": 100, "tax_value": 0}],
    },
    {},
  ],
  "NeDeclarationInputsSchema": [
    {
      "category": "passive", "kapitalunderlag": -5.5, "sparatFordelningsbelopp": 1, "expansionsfondKapitalunderlag": 2, "priorYearSchablonavdrag": 3,
      "priorYearActualCharged": 4, "pfondDesiredAmount": 5,
      "pfondExistingFonder": [{"cohort_year": 2022, "balance": 1.5}, {"cohort_year": 2023, "balance": 2}],
      "expansionsfondExistingBalance": 6, "expansionsfondDesiredChange": -7,
    },
    {"pfondExistingFonder": [{"cohort_year": 2023, "balance": 1}, {"cohort_year": 2023, "balance": 2}]},
    {},
  ],
  "ReplanAccrualFields": [{"period_end": "2026-12-31", "release_day": 15}, {"release_day": None}, {}],
  "SaveStockCountSchema": [
    {
      "fiscal_period_id": UUID, "count_date": "2026-12-31", "roll_forward_note": "x", "note": "y",
      "rows": [
        {
          "description": "Skruv", "article_id": UUID, "category": "supplies", "unit": "st", "quantity": 10.5, "unit_cost": 2.25,
          "write_down_percent": 50,
        }
      ],
    },
    {"fiscal_period_id": UUID, "count_date": "2026-12-31", "rows": [{"description": "Skruv", "quantity": 1, "unit_cost": 1}]},
  ],
  "SignStockCountSchema": [{"signer_name": "Anna", "signed_on": "2026-12-31"}],
  "StartK3TransitionSchema": [{"fiscal_period_id": UUID}],
  "UpdateK3TransitionSchema": [{"deferred_tax_relief": True, "relief_rules": ["35.21", "35.34"], "changed_principles": "x"}, {}],
}  # fmt: skip


# Accepted or refused as they stand, without the one-leaf mutations: Zod 4.6.7 answers a list over its .max() with that
# issue alone, api.common.zod reports the items' issues too (docs/port/FOLLOWUPS.md, platform).
AS_IS: list[tuple[str, object]] = [
  ("NeDeclarationInputsSchema", {"pfondExistingFonder": [{"cohort_year": n, "balance": 1} for n in range(2010, 2021)]}),
  ("NeDeclarationInputsSchema", {"pfondExistingFonder": [{"cohort_year": 2010, "balance": 1}] * 11}),
]


def schema_cases() -> list[list[object]]:
  rng = random.Random(SEED)
  shapes = {name: list(dict.fromkeys(k for base in bases for k in base)) for name, bases in BASES.items()}  # type: ignore[attr-defined]
  # issue_cases starts with the hand-written cases of lib/api/schemas.ts, which are not this oracle's.
  cases = [c for c in issue_cases(rng, shapes) if c["schema"] in BASES]
  for index in range(max(len(b) for b in BASES.values())):
    cases += near_valid_cases({name: bases[index] for name, bases in BASES.items() if index < len(bases)})
  cases += [{"schema": name, "body": {**bases[0], "okänd": 1}} for name, bases in BASES.items()]  # type: ignore[dict-item]
  cases += [{"schema": name, "body": body} for name, body in AS_IS]
  cases += [{"schema": name, "body": body} for name in BASES for body in (None, [], "x", 1)]
  return [[c["schema"], json.dumps(c["body"], ensure_ascii=False)] for c in cases]


def roster_cases() -> list[list[object]]:
  rng = random.Random(SEED)
  names = ["Anna Andersson", " anna andersson ", "Bo Berg", "BO BERG", "Åsa Öst", "\ufeffCarl Citron\u00a0", "", "  "]
  roles = ["styrelseledamot", "styrelseordforande", "vd", "suppleant", "revisor"]
  out: list[list[object]] = [[{"roles": []}, []]]
  for _ in range(300):
    rows = [
      {
        "role": rng.choice(roles),
        "active": rng.random() < 0.8,
        "party": None if rng.random() < 0.1 else {"kind": rng.choice(["person", "person", "person", "company"]), "name": rng.choice(names)},
      }
      for _ in range(rng.randrange(7))
    ]
    out.append([{"roles": rows}, [{"signer_name": rng.choice(names)} for _ in range(rng.randrange(3))]])
  return out


def main() -> None:
  record("parse", schema_cases(), "api13_schemas.expected.json.gz", ORACLE)
  replans = ({}, {"period_end": "2026-12-31"}, {"release_day": None}, {"release_day": 5}, {"other": 1})
  record("replanChanges", [[json.dumps(b)] for b in replans], "api13_replan_changes_something.expected.json.gz", ORACLE)
  record("roster", roster_cases(), "api13_roster_from_roles.expected.json.gz", ORACLE)
  record("ownerValues", [[]], "api13_owner_values.expected.json.gz", ORACLE)


if __name__ == "__main__":
  main()
