"""Record the parity fixtures of vat.api.02 part 1: check reviews, filed periods and what a verifikat moves.

  docs/port/tools/parity/setup.sh                      # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_vat_filed_periods.py

Writes services/api/src/api/tests/parity/vat/*.expected.json.gz. Seeded inputs, so a re-record against the same Accounted
commit reproduces the files.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
OUT = ROOT / "services/api/src/api/tests/parity/vat"
ORACLE = "parity:vat_reviews_oracle.ts"
CHANGES = "src/lib/vat/filed-period-changes.ts"
IMPACT = "src/lib/vat/voucher-vat-impact.ts"
UNDEFINED = {"$undefined": True}

RUTOR = [f"ruta{n}" for n in "05 06 07 08 10 11 12 20 21 22 23 24 30 31 32 35 36 37 38 39 40 41 42 48 49 50 60 61 62".split()]


def declaration(basis25: float = 1200, rc_input: float = 300, overrides: dict[str, float] | None = None, **extra: Any) -> dict[str, Any]:
  """The declaration of check-reviews.test.ts (crm#1171 in small)."""
  rutor = dict.fromkeys(RUTOR, 0) | {"ruta22": basis25, "ruta30": 300, "ruta48": rc_input, "ruta49": 300 - rc_input} | (overrides or {})
  return {
    "period": {"type": "yearly", "year": 2026, "period": 1, "start": "2025-10-19", "end": "2026-09-30"},
    "rutor": rutor,
    "rcInputAccountTotals": {"2645": {"debit": rc_input, "credit": 0}},
    "rcBasisByRate": {"r25": basis25, "r12": 0, "r6": 0},
    "revenueAccountsWithoutRuta": [],
    **extra,
  }


def gap(entry: str, amount: float, missing: float, account: str = "2614") -> dict[str, Any]:
  return {"entryId": entry, "rcOutputAccount": account, "rcOutputAmount": amount, "missingBasisAmount": missing}


GAPS = [gap("je-a9", 100, 400), gap("je-a10", 150, 600), gap("je-a54", 50, 200)]
OSS = {"account_number": "2619", "account_name": "Utgående moms OSS", "amount": 812.5}
FEE = {"account_number": "3543", "account_name": "X", "amount": 1}


def suite_cases() -> list[list[Any]]:
  """Every declaration and gap list check-reviews.test.ts reads findings or fingerprints of."""
  moved = [{**GAPS[0], "rcOutputAmount": 101}, *GAPS[1:]]
  return [
    [declaration(), GAPS],
    [declaration(), None],
    [declaration(0, overrides={"ruta22": 0}), GAPS],
    [declaration(rc_input=100), []],
    [declaration(rc_input=100), GAPS],
    [declaration(rc_input=0), []],
    [declaration(), GAPS[::-1]],
    [declaration(), [*GAPS, gap("je-a60", 25, 100)]],
    [declaration(), moved],
    [declaration(overrides={"ruta22": 1100, "ruta21": 100}), GAPS],
    [declaration(rcBasisByRate={"r25": 1200.5, "r12": 0, "r6": 0}), GAPS],
    [declaration(overrides={"ruta05": 50000, "ruta10": 12500}), GAPS],
    [declaration(rc_input=100, rcInputAccountTotals={"2645": {"debit": 120, "credit": 0}}), []],
    [declaration(1300, 325, {"ruta30": 325, "ruta49": 0}), [*GAPS, gap("je-a62", 25, 100)]],
    [declaration(vatAccountsWithoutRuta=[OSS]), []],
    [declaration(vatAccountsWithoutRuta=[{**OSS, "amount": 900}]), []],
    [declaration(vatAccountsWithoutRuta=[OSS], revenueAccountsWithoutRuta=[FEE]), []],
  ]


def amount(rng: random.Random) -> float:
  return rng.choice([0, 0, 1, -1]) * rng.choice([rng.randrange(1, 10**7) / 100, rng.randrange(1, 10**5), rng.randrange(1, 10**9) / 1000])


def review_cases(rng: random.Random) -> list[list[Any]]:
  cases = []
  for _ in range(600):
    basis = {f"r{rate}": amount(rng) for rate in (25, 12, 6)}
    extra: dict[str, Any] = {"rcBasisByRate": rng.choice([basis, basis, UNDEFINED])}
    for key, prefix in (("revenueAccountsWithoutRuta", "35"), ("vatAccountsWithoutRuta", "26")):
      names = [{"account_number": f"{prefix}{rng.randrange(10, 99)}", "account_name": "Konto å", "amount": amount(rng)} for _ in range(rng.randrange(4))]
      extra[key] = names
    extra["rcInputAccountTotals"] = {a: {"debit": abs(amount(rng)), "credit": abs(amount(rng))} for a in ("2647", "2645") if rng.random() < 0.7}
    overrides = {ruta: amount(rng) for ruta in RUTOR if rng.random() < 0.5}
    gaps = rng.choice(
      [
        None,
        [gap(f"je-{rng.choice('aåÄz')}{rng.randrange(99)}", amount(rng), amount(rng), rng.choice(["2614", "2624", "2634"])) for _ in range(rng.randrange(6))],
      ]
    )
    cases.append([declaration(amount(rng), amount(rng), overrides, **extra), gaps])
  return cases


SHAPE_ACCOUNTS = [
  "2611", "2614", "2621", "2641", "2645", "2618", "2617", "2648", "2650", "1650", "1630", "2012", "3001", "3740", "3980", "3541", "4535", "5410", "1930", "1510", "2440",
]  # fmt: skip


def lines_of(rng: random.Random, accounts: list[str]) -> list[dict[str, Any]]:
  lines = []
  for _ in range(rng.randrange(1, 6)):
    debit = rng.choice([0, rng.randrange(1, 10**6) / 100])
    lines.append(
      {"account_number": rng.choice(accounts), "debit_amount": debit, "credit_amount": 0 if debit else rng.choice([0, rng.randrange(1, 10**6) / 100])}
    )
  return lines


def baseline_cases() -> list[list[Any]]:
  days = ["2026-07-15", "2026-07-31", "2026-08-10", "2026-10-03", "2026-03-28", "2025-12-31"]
  signed: list[Any] = [
    UNDEFINED,
    None,
    "2026-10-05T18:30:43.000Z",
    "2026-10-02T22:30:42.837Z",
    "2026-08-21T14:30:00Z",
    "2026-07-31T21:59:59Z",
    "2026-07-31T21:59:59.001Z",
    "2026-07-31T12:00:00Z",
  ]
  return [[{"filed_on": on, "period_end": end}, at] for on in days for end in ("2026-07-31", "2026-01-31", "2026-10-31") for at in signed]


def import_cases(rng: random.Random) -> list[list[Any]]:
  def entry(n: int) -> dict[str, Any]:
    at = f"2026-0{rng.randrange(7, 10)}-{rng.randrange(1, 29):02d}T10:0{rng.randrange(3)}:00+00:00"
    committed = at if rng.random() < 0.9 else None
    return {
      "id": f"e{n}",
      "source_type": rng.choice(["import", "import", "manual"]),
      "import_batch_id": rng.choice([None, "b1", "b2"]),
      "committed_at": committed,
      "created_at": at,
    }

  return [[[entry(n) for n in range(rng.randrange(6))], "2026-08-10T21:59:59Z"] for _ in range(300)]


def extraction_cases() -> list[list[Any]]:
  rates = [[], [0], [0.25], [0.25, 0.25, 0], [0.25, 0.12], [0.25, 0.12, 0]]
  breakdowns: list[Any] = [
    UNDEFINED, None, [], [{"rate": 25, "amount": 250}], [{"rate": 25, "amount": 250}, {"rate": 12, "amount": 12}], [{"rate": 0.25, "amount": 250}, {"rate": 0.12, "amount": 12}],
    [{"rate": "25", "amount": "250.5"}], [{"rate": "25 %", "amount": 250}], [{"rate": 25}], [{"rate": 25, "amount": None}], [{"rate": 0, "amount": 0}], [{"rate": None, "amount": 5}],
    [{"rate": 1, "amount": 5}], [{"rate": 25, "amount": 1}, {"rate": 25, "amount": 2}],
  ]  # fmt: skip
  totals: list[Any] = [UNDEFINED, None, {}, {"vatAmount": None}, {"vatAmount": 3864.11}, {"vatAmount": "100"}, {"vatAmount": "1 000 kr"}, {"vatAmount": 0}]
  return [[{"vatBreakdown": b, "totals": t}, r] for r in rates for b in breakdowns for t in totals] + [[None, [0.25]], [UNDEFINED, [0.25]]]


def lock_cases(rng: random.Random) -> list[list[Any]]:
  def year(y: int) -> dict[str, Any]:
    return {
      "id": f"fy-{y}",
      "period_start": f"{y}-01-01",
      "period_end": f"{y}-12-31",
      "is_closed": rng.choice([True, False, None]),
      "locked_at": rng.choice([None, None, "2026-01-15T08:00:00Z"]),
    }

  ends = ["2024-12-31", "2025-12-31", "2026-01-31", "2026-09-30", "2026-12-31", "2027-03-31"]
  locks: list[Any] = [UNDEFINED, None, "2025-06-30", "2025-12-31", "2026-09-29", "2026-09-30", "2027-12-31"]
  return [[rng.choice(ends), rng.choice(locks), [year(y) for y in (2026, 2024, 2025) if rng.random() < 0.8]] for _ in range(400)]


def main() -> None:
  rng = random.Random(20261224)
  shares = {
    "e1": [{"target_account": "3001", "share": 1, "accrued_share": 0}],
    "e2": [{"target_account": "3001", "share": 0.333333333333, "accrued_share": 0.5}, {"target_account": "3002", "share": 0.666666666667, "accrued_share": 0}],
  }
  interim = ["2970", "2990", "1790", "1700", "29700", "3001", "2611", "1510"]
  own = {"3541": {"box": "ruta05", "side": "credit"}, "5410": {"box": "ruta21", "side": "debit"}, "2617": {"box": "ruta10", "side": "credit"}}
  sales = [lines_of(rng, SHAPE_ACCOUNTS) for _ in range(1500)]
  recordings: list[tuple[str, str, str, list[list[Any]]]] = [
    ("review_findings", ORACLE, "reviewFindings", [*suite_cases(), *review_cases(rng)]),
    ("read_deferred_sale_lines", ORACLE, "deferredSale", [[rng.choice(["e1", "e2", "e3"]), lines_of(rng, interim), shares] for _ in range(400)]),
    (
      "rutor_change_of_lines",
      ORACLE,
      "rutorChange",
      [[lines, own if n % 2 else {}, rng.choice([[], ["3001"], ["5410", "2611"]])] for n, lines in enumerate(sales)],
    ),
    ("momsredovisning_shape_of_lines", IMPACT, "momsredovisningShapeOfLines", [[lines, rng.choice([["1630"], ["1630", "2012"]])] for lines in sales]),
    ("filing_baseline", CHANGES, "filingBaseline", baseline_cases()),
    ("baseline_after_imports", CHANGES, "baselineAfterImports", import_cases(rng)),
    ("stated_vat_from_extraction", "src/lib/vat/document-vat.ts", "statedVatFromExtraction", extraction_cases()),
    ("filed_period_lock", "src/lib/vat/filed-period-lock.ts", "filedPeriodLock", lock_cases(rng)),
  ]
  with tempfile.TemporaryDirectory() as directory:
    for name, module, export, cases in recordings:
      inputs = Path(directory) / f"{name}.cases.json"
      inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}, ensure_ascii=False))
      subprocess.run(["node", str(HERE / "run.mjs"), module, export, str(inputs), "--out", str(OUT / f"{name}.expected.json.gz")], check=True)


if __name__ == "__main__":
  main()
