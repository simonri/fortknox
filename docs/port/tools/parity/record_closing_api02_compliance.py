"""Record the closing.api.02 (part 2) fixtures from Accounted (PLAN §6.2): what the årsredovisning still lacks.

  docs/port/tools/parity/setup.sh                                        # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_closing_api02_compliance.py   # writes five .expected.json.gz

closing_compliance_oracle.ts: capabilities (every form, framework, eligibility and set of release flags), eligibility (answered,
unanswered and refused profiles, sizes on both sides of every threshold), completeness (reports with each part present, blank,
wrong and absent at every stage, dates in and out of order), the omission of the kassaflödesanalys, and the check of the printed
statements against the iXBRL statements.
"""

import itertools
import json
import os
import random
import subprocess
import tempfile
from collections.abc import Iterable, Iterator
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/closing"

type Row = dict[str, object]

FORMS = ["aktiebolag", "aktiebolag", "ekonomisk_forening", "bostadsrattsforening", "ideell_forening", "enskild_firma", "handelsbolag", "unknown"]
SWITCHES = ["", "true", "TRUE", "1"]
TEXTS = ["Text.", "Text.", "Text.", "", "  \u00a0"]
CONFIRMED = "2026-02-01T10:00:00Z"
DAYS = [
  "2025-12-30",
  "2025-12-31",
  "2026-01-01",
  "2026-03-15",
  "2026-03-20",
  "2026-03-21",
  "2026-06-30",
  "2026-07-01",
  "2027-02-30",
  "snart",
  "2025-12-31T22:59:59+00:00",
  "2025-12-31T23:30:00+00:00",
  "2026-03-20T23:30:00.123456+00:00",
  "2026-06-30T21:59:00Z",
]
PERIODS = [("2025-01-01", "2025-12-31")] * 6 + [
  ("2024-01-31", "2025-07-31"),
  ("2024-07-01", "2025-12-31"),
  ("2024-06-30", "2025-12-31"),
  ("2025-09-01", "2026-08-31"),
  ("2025-12-31", "2025-01-01"),
  ("2025-02-30", "2025-12-31"),
  ("", "2025-12-31"),
]
AMOUNTS = [0, 0, 100, 25000, 50000, 75000, 74999.99, 75000.004, 150000, -12000, -0.4, 1234567.5, 0.1]
ACCOUNTS = ["1220", "1229", "1510", "1630", "1930", "2081", "2083", "2084", "2091", "2099", "2110", "2240", "2350", "2440", "2510"]
RESULT_ACCOUNTS = ["3010", "3740", "4010", "5010", "7010", "8310", "8410", "8811", "8910"]


def flags(rng: random.Random) -> list[str]:
  return [rng.choice(["", "true"]) for _ in range(3)]


def answer(rng: random.Random, no: int = 6) -> bool | None:
  return rng.choice([None, True] + [False] * no)


def profile(rng: random.Random) -> Row:
  complete = rng.random() < 0.5
  confirmed = [CONFIRMED] * 8 + [None]
  return {
    "id": None,
    "company_id": "company",
    "fiscal_period_id": "period",
    "is_public_limited_company": False if complete else answer(rng),
    "is_in_liquidation": False if complete else answer(rng),
    "securities_traded_on_regulated_market": False if complete else answer(rng),
    "is_parent_company": answer(rng),
    "parent_group_size": rng.choice([None, "none", "small", "large"]),
    "prepares_consolidated_accounts": answer(rng, 1),
    "has_foreign_branch": False if complete else answer(rng),
    "has_crypto_assets": False if complete else answer(rng),
    "has_share_based_payments": False if complete else answer(rng),
    "has_convertible_debt": False if complete else answer(rng),
    "building_revenue_share_pct": rng.choice([None, 0, 74.99, 75, 100]),
    "has_material_deferred_tax": answer(rng, 2),
    "previous_year_framework": rng.choice([None, "k2", "k3", "none"]),
    "has_other_temporary_differences": answer(rng, 3),
    "reporting_currency": rng.choice(["SEK"] * 8 + ["EUR"]),
    "auditor_report_required": answer(rng, 2),
    "auditor_report_included": rng.random() < 0.5,
    "auditor_firm_name": None,
    "auditor_opinion": None,
    "dividend_prudence_confirmed": answer(rng, 1),
    "narrative_confirmed_at": rng.choice(confirmed),
    "k2_assessment_confirmed_at": rng.choice(confirmed),
    "signer_roster_confirmed_at": rng.choice(confirmed),
    "updated_at": None,
  }


def metrics(rng: random.Random) -> Row:
  def year() -> Row:
    return {
      "employees": rng.choice([0, 2, 3, 3.5, 50, 51, 60, None] if rng.random() < 0.6 else [2, 51]),
      "balance_sheet_total": rng.choice([0, 1_500_000, 1_500_000.01, 40_000_000, 41_000_000, 50_000_000] + [None] * (rng.random() < 0.2)),
      "net_revenue": rng.choice([0, 3_000_000, 3_000_001, 80_000_000, 80_000_001, 90_000_000] + [None] * (rng.random() < 0.2)),
    }

  return {"current": year(), "previous": year() if rng.random() < 0.85 else None}


def capabilities() -> Iterator[list[object]]:
  forms = list(dict.fromkeys(FORMS))
  for given in itertools.product(["", "true"], repeat=3):
    for case in itertools.product(forms, ["k2", "k3"], [None, False, True]):
      yield [list(given), *case]
  for value in SWITCHES:
    yield [[value] * 3, "aktiebolag", "k3", True]


def eligibility() -> Iterator[list[object]]:
  rng = random.Random("closing.api.02 eligibility")
  for _ in range(900):
    entry: Row = {
      "entityType": rng.choice(FORMS),
      "framework": rng.choice(["k2", "k3"]),
      "periodStart": (start := rng.choice(["2025-01-01", "2025-06-30", "2025-07-01", "2025-12-31", "2026-01-01"])),
      "periodEnd": rng.choice(["2026-12-30", "2026-12-31"]) if start > "2025-01-01" else "2025-12-31",
      "profile": profile(rng),
      "metrics": metrics(rng),
    }
    if rng.random() < 0.8:
      entry["k3"] = {
        "firstYear": rng.choice(["not_first", "not_first", "new_company", "after_k2", "unknown"]),
        "deferredTaxBooked": rng.choice([[], [], ["konto 2240"], ["konto 2240", "konto 8940"]]),
        "temporaryDifferenceHints": rng.choice([[], ["byggnader"], ["byggnader", "leasing"]]),
      }
    yield [flags(rng), entry]


def equity_year(rng: random.Random, name: str, closing: float) -> Row:
  opening, movement = rng.randint(-500, 500), rng.randint(-500, 500)
  ties = rng.random() < 0.8
  return {
    "name": name,
    "posts": [
      {
        "label": "Balanserat resultat",
        "opening": opening,
        "movements": {"arets_resultat": movement, "utdelning": closing - opening - movement + (0 if ties else 1)},
        "closing": closing,
      }
    ],
    "totals": {"closing": closing},
  }


def report(rng: random.Random, framework: str) -> Row:
  entity_type = rng.choice(FORMS)
  start, end = rng.choice(PERIODS)
  result = rng.choice([20, 0, -1500.5, 0.1 + 0.2, 790296])
  keyed = rng.random() < 0.6
  equity = rng.choice(AMOUNTS)
  odd = rng.random() < 0.15

  def row(label: str, key: str, current: float | None) -> Row:
    return {"label": label, "current": current, "previous": None, **({"semantic_key": key} if keyed else {})}

  liabilities = [
    row("Aktiekapital", "balance_sheet_share_capital", rng.choice([None, 0, 25000, 50000, 150000])),
    row("Årets resultat", "balance_sheet_current_year_result", result if rng.random() < 0.9 else rng.choice([None, 21])),
    row("Summa eget kapital", "balance_sheet_equity_total", equity),
  ]
  if rng.random() < 0.4:
    liabilities.append(row("Förlagsinsatser", "balance_sheet_forlagsinsatser", rng.choice([0, 50000, None])))
  total = rng.choice([100, 100.004])
  out: Row = {
    "accounting_framework": framework,
    "company": {
      "name": rng.choice(TEXTS),
      "org_number": rng.choice(["556012-5790", "5560125790", "165560125790", "556012-5791", ""]),
      "registered_office": rng.choice([*TEXTS, None]),
      "entity_type": entity_type,
    },
    "fiscal_period": {"id": "p", "name": "2025", "period_start": start, "period_end": end},
    "previous_period": rng.choice([None, {"id": "q", "name": "2024", "period_start": "2024-01-01", "period_end": "2024-12-31"}]),
    "forvaltningsberattelse": {
      "description": rng.choice(TEXTS),
      "important_events": rng.choice(TEXTS),
      "resultatdisposition": rng.choice(TEXTS),
      "resultatdisposition_amounts": {
        "current_year_result": result if rng.random() < 0.9 else 22,
        "total": rng.choice([100, 50.004, -100]),
        "proposed_dividend": rng.choice([0, 0, 50, 50.01, 101]),
      },
      "agm_date": rng.choice([None, "", *DAYS[:10]]) if rng.random() < 0.5 else "2026-03-20",
      **(
        {}
        if rng.random() < 0.2
        else {
          "member_disclosures": None
          if rng.random() < 0.2
          else {
            "member_count_change": rng.choice([*TEXTS, None]),
            "insatser_repayable_next_year": rng.choice([None, 0, 12500]),
            "forlagsinsatser_dividend_right": rng.choice([*TEXTS, None]),
            "forlagsinsatser_redeemable_two_years": rng.choice([None, 0, 500]),
          }
        }
      ),
    },
    "balansrakning": {
      "total_assets": total,
      "total_equity_liabilities": total if rng.random() < 0.9 else 100.01,
      "total_assets_previous": rng.choice([None, 90, 90]),
      "total_equity_liabilities_previous": rng.choice([None, 90, 90]),
      "assets": [] if odd else [{"label": "Bank", "current": 100, "previous": None}],
      "equity_liabilities": liabilities,
    },
    "resultatrakning": [
      {"label": "Nettoomsättning", "current": 20, "previous": None},
      *([] if odd and rng.random() < 0.5 else [row("Årets resultat", "income_statement_result", result)]),
    ],
    "noter": rng.choice([[], [{"number": 1, "title": "Principer", "body": "Text"}], [{"number": 1, "title": "Principer", "body": "Text"}]]),
    "signatures": [
      {"role": "Styrelseledamot", "name": "Anna", "signed_at": rng.choice([None, *DAYS]) if rng.random() < 0.5 else "2026-03-15"}
      for _ in range(rng.choice([0, 1, 1, 2]))
    ],
    "warnings": rng.choice([[], ["En varning."], ["En varning.", "En till."]]),
  }
  if rng.random() < 0.3:
    out["errors"] = rng.choice([[], ["Ett fel."]])
  if rng.random() < 0.3:
    out["result_pending_close"] = {"result": rng.choice(AMOUNTS), "carried_in": rng.choice([0, 0.4, -0.5, 0.5, 12345])}
  if framework == "k3" and rng.random() < 0.8:
    open_ = {"id": "not.x", "code": "AR-K3-NOTE-X", "title": "Väsentliga händelser", "placement": "note", "status": "missing", "message": None}
    unsupported = {**open_, "code": "AR-K3-Y", "placement": "management_report", "status": "unsupported", "message": "Stöds inte."}
    out["k3_disclosures"] = rng.choice([[], [open_], [unsupported, {**open_, "status": "met"}]])
  if framework == "k3" and rng.random() < 0.6:
    rule = rng.choice(["allowed", "requires_confirmation", "forbidden"])
    omission: Row = {"rule": rule, "requested": rng.random() < 0.8, "confirmed": rng.random() < 0.5, "omitted": rng.random() < 0.3}
    if rng.random() < 0.3:
      omission["required_by_form"] = True
    out["kassaflodesanalys_omission"] = omission
  if rng.random() < 0.6:
    closing = round(equity) if rng.random() < 0.8 else 77
    spec: Row = {"current": equity_year(rng, "2025", closing), "previous": rng.choice([None, equity_year(rng, "2024", 40)])}
    if rng.random() < 0.8:
      spec["integrity_issues"] = rng.choice([[], [], ["Böckerna stämmer inte."]])
    out["equity_specification"] = spec
  return out


def completeness() -> Iterator[list[object]]:
  rng = random.Random("closing.api.02 completeness")
  scope = {"code": "AR-SCOPE-ENTITY", "severity": "error", "section": "scope", "message": "Formen."}
  for _ in range(900):
    entry: Row = {
      "report": report(rng, rng.choice(["k2", "k3"])),
      "profile": profile(rng),
      "eligibility": {"issues": rng.choice([[], [], [scope]]), "digital_issues": []},
      "stage": rng.choice(["draft", "signing", "filing", "filing"]),
      "todayIso": "2026-03-20",
      "disclosures": {
        **{
          f"{key}_confirmed": rng.random() < 0.85
          for key in ("long_term_debt_over_five_years", "securities_pledged", "contingent_liabilities", "parent_company")
        },
        "agm_disposition_outcome": rng.choice([None, "proposal_approved", "alternative_decision"]),
        "agm_disposition_decision": rng.choice([None, "", " ", "Vinsten delas ut."]),
      },
    }
    if rng.random() < 0.6:
      entry["shareRegister"] = rng.choice(
        [
          None,
          {"status": "mismatch", "register_shares": 1000, "settings_shares": 50000, "aktiekapital": 50000, "kvotvarde": 1},
          {"status": "mismatch", "register_shares": 1234567, "settings_shares": 500, "aktiekapital": None, "kvotvarde": None},
          {"status": "match", "register_shares": 500, "settings_shares": 500, "aktiekapital": 50000, "kvotvarde": 100},
          {"status": "settings_empty", "register_shares": 500, "settings_shares": None, "aktiekapital": None, "kvotvarde": None},
        ]
      )
    yield [flags(rng), entry]


def cash_flow_omission() -> Iterator[list[object]]:
  rng = random.Random("closing.api.02 cash flow omission")
  for _ in range(300):
    yield [
      {
        "accounting_framework": rng.choice(["k3", "k3", "k3", "k2"]),
        "company": {"entity_type": rng.choice(FORMS)},
        "kassaflodesanalys": {"total_cash_flow": 1},
        "warnings": rng.choice([[], ["En varning."]]),
        "disclosures": {"omit_kassaflodesanalys": rng.random() < 0.5, "kassaflodesanalys_omission_confirmed": rng.random() < 0.5},
      },
      {"size_classification": rng.choice(["smaller", "larger", "unknown"])},
      metrics(rng),
      profile(rng),
    ]


def trial_balances(rng: random.Random) -> Row:
  def lines(accounts: Iterable[str]) -> list[Row]:
    out = []
    for account in accounts:
      amount = round(rng.uniform(-90000, 90000), 2)
      side = {"closing_debit": max(amount, 0), "closing_credit": max(-amount, 0)}
      out.append({"account_number": account, "account_name": f"Konto {account}", **side})
    return out

  balances = lines(sorted(rng.sample(ACCOUNTS, 8)))
  return {"full": balances, "preClosing": [*balances, *lines(sorted(rng.sample(RESULT_ACCOUNTS, 4)))]}


def ixbrl_statements() -> Iterator[list[object]]:
  rng = random.Random("closing.api.02 ixbrl statements")
  for _ in range(120):
    printed = {"current": trial_balances(rng), "previous": rng.choice([None, trial_balances(rng)])}
    tagged = json.loads(json.dumps(printed))
    if rng.random() < 0.5:
      moved = rng.choice(tagged["current"]["full"] + tagged["current"]["preClosing"])
      moved["account_number"] = rng.choice(ACCOUNTS if moved["account_number"] < "3" else RESULT_ACCOUNTS)
    yield [rng.choice(FORMS), rng.choice(["k2", "k3"]), printed, tagged]


def main() -> None:
  OUT.mkdir(parents=True, exist_ok=True)
  recordings = {
    "capabilities": capabilities,
    "eligibility": eligibility,
    "completeness": completeness,
    "cashFlowOmission": cash_flow_omission,
    "ixbrlStatements": ixbrl_statements,
  }
  with tempfile.TemporaryDirectory() as tmp:
    for export, cases in recordings.items():
      inputs = Path(tmp) / f"{cases.__name__}.json"
      inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases()]}))
      out = OUT / f"{cases.__name__}.expected.json.gz"
      command = ["node", str(HERE / "run.mjs"), str(HERE / "closing_compliance_oracle.ts"), export, str(inputs), "--out", str(out)]
      subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


if __name__ == "__main__":
  main()
