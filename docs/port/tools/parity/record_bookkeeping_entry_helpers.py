"""Re-record bookkeeping.api.05's parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                       # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_bookkeeping_entry_helpers.py   # writes the *.expected.json.gz files

Covers src/lib/bookkeeping/engine.ts validateBalance (the double sums, öre-rounded, of a verifikat's lines),
src/lib/bookkeeping/entry-preview.ts toEntryPreview (the dry-run preview the Bokför operations show) and
src/lib/bookkeeping/fiscal-year-gaps.ts (findFiscalYearGaps, describeFiscalYearGap). The inputs are seeded, so a
re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import random
import subprocess
import tempfile
from datetime import date, timedelta
from pathlib import Path

from record_money import encode

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
BOOKKEEPING = HERE.parents[3] / "services/api/src/api/tests/parity/bookkeeping"
ENGINE = "src/lib/bookkeeping/engine.ts"
PREVIEW = "src/lib/bookkeeping/entry-preview.ts"
GAPS = "src/lib/bookkeeping/fiscal-year-gaps.ts"
SEED = 20261117

ACCOUNTS = ["1930", "1510", "2440", "2611", "2641", "3001", "3740", "5010", "6110", "7832", "1229"]


def _amount(rng: random.Random) -> object:
  kind = rng.randrange(6)
  if kind == 0:
    return 0
  if kind == 1:
    return rng.randint(1, 10**7) / 100
  if kind == 2:
    return rng.randint(1, 10**6) / 1000
  if kind == 3:
    return rng.choice((0.1, 0.2, 0.3, 33.33, 33.34, 1.005, 2.675, 0.005, 0.015, 15999.75, 0.25))
  if kind == 4:
    return None
  return rng.randint(1, 100000)


def _lines(rng: random.Random) -> list[dict[str, object]]:
  lines: list[dict[str, object]] = []
  for _ in range(rng.randint(0, 6)):
    line: dict[str, object] = {"account_number": rng.choice(ACCOUNTS)}
    side = rng.randrange(3)
    debit, credit = _amount(rng), _amount(rng)
    if side == 0:
      line["debit_amount"], line["credit_amount"] = debit, 0
    elif side == 1:
      line["debit_amount"], line["credit_amount"] = 0, credit
    else:
      line["debit_amount"], line["credit_amount"] = debit, credit
    for key in ("debit_amount", "credit_amount"):
      if line[key] is None:
        del line[key]
      elif isinstance(line[key], float):
        line[key] = encode(line[key])  # type: ignore[arg-type]
    if rng.random() < 0.3:
      line["line_description"] = rng.choice(("Hyra", "", "Moms 25 %"))
    if rng.random() < 0.2:
      line["dimensions"] = rng.choice(({}, {"1": "KS1"}, {"6": "P1", "1": "KS2"}))
    lines.append(line)
  return lines


def balanced_lines(rng: random.Random) -> list[dict[str, object]]:
  """A balanced verifikat: the debit split credited back in one line, the double drift included."""
  parts = [rng.randint(1, 10**6) / 100 for _ in range(rng.randint(1, 4))]
  lines: list[dict[str, object]] = [{"account_number": rng.choice(ACCOUNTS), "debit_amount": p, "credit_amount": 0} for p in parts]
  lines.append({"account_number": "1930", "debit_amount": 0, "credit_amount": sum(parts)})
  return lines


def balance_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = [
    [[{"account_number": "1930", "debit_amount": 1000, "credit_amount": 0}, {"account_number": "3001", "debit_amount": 0, "credit_amount": 1000}]],
    [
      [
        {"account_number": "1930", "debit_amount": 33.33},
        {"account_number": "1930", "debit_amount": 33.33},
        {"account_number": "1930", "debit_amount": 33.34},
        {"account_number": "3001", "credit_amount": 100},
      ]
    ],
    [[]],
  ]
  cases += [[_lines(rng)] for _ in range(1500)]
  cases += [[balanced_lines(rng)] for _ in range(1500)]
  return cases


def preview_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  for i in range(800):
    lines = balanced_lines(rng) if i % 2 else _lines(rng)
    cases.append([{"fiscal_period_id": f"period-{i}", "entry_date": "2026-03-15", "description": f"Verifikat {i}", "source_type": "manual", "lines": lines}])
  # f55bc8614: the period is optional (a skattekonto stager previews without resolving it); a falsy one is left out.
  unresolved = [{"account_number": "1630", "debit_amount": 100, "credit_amount": 0}, {"account_number": "1930", "debit_amount": 0, "credit_amount": 100}]
  for period in ({}, {"fiscal_period_id": ""}, {"fiscal_period_id": None}):
    cases.append([{**period, "entry_date": "2026-03-15", "description": "Skattekonto", "source_type": "manual", "lines": unresolved}])
  return cases


def _period(i: int, start: date, end: date) -> dict[str, str]:
  return {"id": f"p{i}", "name": f"Räkenskapsår {start.year}", "period_start": start.isoformat(), "period_end": end.isoformat()}


def gap_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = [[[]]]
  for _ in range(600):
    periods = []
    cursor = date(rng.randint(2015, 2026), rng.choice((1, 5, 7, 9)), 1)
    for i in range(rng.randint(1, 6)):
      length = rng.choice((365, 364, 180, 540, 400))
      end = cursor + timedelta(days=length)
      periods.append(_period(i, cursor, end))
      shift = rng.choice((1, 1, 1, 2, 30, 366, -10, 0, 732))
      cursor = end + timedelta(days=shift)
    rng.shuffle(periods)
    cases.append([periods])
  # Month-end and leap boundaries for the day shift.
  cases.append([[_period(0, date(2023, 3, 1), date(2024, 2, 28)), _period(1, date(2024, 3, 1), date(2025, 2, 28))]])
  cases.append([[_period(0, date(2023, 1, 1), date(2023, 12, 31)), _period(1, date(2024, 3, 1), date(2025, 2, 28))]])
  return cases


def record(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path, *, server: bool = False) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}, ensure_ascii=False))
  # engine.ts is behind `server-only` at f55bc8614: it loads with the react-server condition, as Next.js resolves it.
  conditions = ["--conditions", "react-server"] if server else []
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out), *conditions], check=True)


def main() -> None:
  rng = random.Random(SEED)
  BOOKKEEPING.mkdir(exist_ok=True)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record(ENGINE, "validateBalance", balance_cases(rng), BOOKKEEPING / "engine_validate_balance.expected.json.gz", t, server=True)
    record(PREVIEW, "toEntryPreview", preview_cases(rng), BOOKKEEPING / "entry_preview.expected.json.gz", t, server=True)
    gaps = gap_cases(rng)
    record(GAPS, "findFiscalYearGaps", gaps, BOOKKEEPING / "fiscal_year_gaps_find.expected.json.gz", t)
    described = [
      [{"after": p[0], "before": p[1], "missing_from": "2025-01-01", "missing_to": "2025-12-31"}] for (periods,) in gaps if len(periods) > 1 for p in [periods]
    ]
    record(GAPS, "describeFiscalYearGap", described, BOOKKEEPING / "fiscal_year_gaps_describe.expected.json.gz", t)


if __name__ == "__main__":
  main()
