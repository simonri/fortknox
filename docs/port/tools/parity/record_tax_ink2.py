"""Record the tax.api.01 part 2 parity fixtures from Accounted (PLAN §6.2): the INK2 declaration and its SRU files.

  docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_tax_ink2.py           # writes the ink2_*.expected.json.gz files

| Fixture (under tax/)        | TS                                     | Python                                                   |
| --------------------------- | -------------------------------------- | -------------------------------------------------------- |
| ink2_tables...              | parity:tax_ink2_oracle.ts#tables       | api.tax.ink2.account_mappings / types, sign rules, rates |
| ink2_declaration...         | parity:tax_ink2_oracle.ts#declaration  | api.tax.ink2.engine, api.tax.ink2.sru_generator          |
| ink2_display_rows...        | parity:tax_ink2_oracle.ts#displayRows  | api.tax.ink2.types                                       |
| ink2_sru_stamps...          | parity:tax_ink2_oracle.ts#sruStamps    | api.tax.sru                                              |
"""

import calendar
import json
import os
import random
import subprocess
import tempfile
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
TAX = HERE.parents[3] / "services/api/src/api/tests/parity/tax"

ASSETS = ["1010", "1088", "1110", "1220", "1310", "1385", "1410", "1510", "1573", "1630", "1650", "1710", "1910", "1930", "1305", "1398", "1500"]
DEBTS = ["2010", "2081", "2091", "2098", "2150", "2210", "2350", "2440", "2510", "2512", "2518", "2611", "2641", "2650", "2710", "2893", "2920", "2990"]
FONDS = ["2110", "2120", "2121", "2124", "2125", "2127", "2129", "2130", "2139"]
INCOME = ["3001", "3002", "3003", "3740", "3850", "3901", "3960", "8012", "8113", "8210", "8311", "8810", "8819", "8820", "8850", "8860"]
COSTS = ["4010", "4600", "4960", "4990", "5010", "6570", "7010", "7411", "7412", "7420", "7533", "7740", "7832", "7960", "8070", "8410", "8811", "8830", "8840"]
TAXES = ["8910", "8920", "8990", "8999"]


def _amount(rng: random.Random) -> int:
  """An amount in öre: whole kronor half the time."""
  kronor = rng.choice([rng.randint(0, 9), rng.randint(10, 9_999), rng.randint(10_000, 900_000)])
  return kronor * 100 + (rng.randint(0, 99) if rng.random() < 0.5 else 0)


def _row(account: str, closing: int, opening: int = 0) -> dict[str, object]:
  """A trial balance row from debit-positive öre."""
  moved = closing - opening
  sides = {"opening": opening, "period": moved, "closing": closing}
  row: dict[str, object] = {"account_number": account, "account_name": f"Konto för {account}" if account != "4010" else "", "account_class": int(account[0])}
  for side, ore in sides.items():
    row[f"{side}_debit"] = max(ore, 0) / 100
    row[f"{side}_credit"] = max(-ore, 0) / 100
  return row


def _period(rng: random.Random, id_: str, previous: str | None) -> dict[str, object]:
  start = date(rng.choice([2018, 2020, 2021, 2023, 2024, 2025, 2025, 2026]), rng.choice([1, 1, 1, 5, 7, 9]), rng.choice([1, 1, 1, 1, 1, 1, 15]))
  months = start.year * 12 + start.month - 1 + rng.choice([12, 12, 12, 12, 6, 18, 20]) - 1
  end = date(months // 12, months % 12 + 1, calendar.monthrange(months // 12, months % 12 + 1)[1])
  return {
    "id": id_,
    "name": f"Räkenskapsår {start.year}",
    "period_start": start.isoformat(),
    "period_end": end.isoformat() if rng.random() < 0.95 else end.replace(day=20).isoformat(),
    "is_closed": rng.random() < 0.7,
    "closing_entry_id": "closing" if rng.random() < 0.5 else None,
    "previous_period_id": previous,
  }


def _books(rng: random.Random, id_: str, previous: str | None) -> dict[str, object]:
  balances: dict[str, tuple[int, int]] = {}
  for pool, sign, most in ((ASSETS, 1, 7), (DEBTS, -1, 7), (INCOME, -1, 6), (COSTS, 1, 7), (TAXES, 1, 1)):
    for account in rng.sample(pool, rng.randint(0, most)):
      balances[account] = (sign * _amount(rng) * (-1 if rng.random() < 0.2 else 1), 0)
  if rng.random() < 0.5:
    for account in rng.sample(FONDS, rng.randint(1, 3)):
      opening = -_amount(rng) * (-1 if rng.random() < 0.05 else 1)
      balances[account] = (rng.choice([opening, 0, opening // 2, opening - _amount(rng)]), opening if rng.random() < 0.85 else 0)
  if rng.random() < 0.4 and "7411" in balances:
    balances["7533"] = (round(balances["7411"][0] * 0.2426), 0)
  # The rest sits in the bank, so the books tie before the closing (most of the time).
  if rng.random() < 0.85:
    balances["1930"] = (balances.get("1930", (0, 0))[0] - sum(closing for closing, _ in balances.values()), 0)
  accounts = sorted(balances)
  result = [a for a in accounts if a[0] in "345678"]
  closed = dict(balances)
  how = rng.random()
  if how < 0.6:  # the resultatavslut
    closed["2099"] = (sum(balances[a][0] for a in result), 0)
    closed.update((a, (0, 0)) for a in result)
  elif how < 0.75 and result:  # a part of the result moved
    part = balances[result[0]][0] // 3
    closed["2099"] = (part, 0)
    closed[result[0]] = (balances[result[0]][0] - part, 0)
  pre = balances if rng.random() < 0.93 else closed

  def share(total: float) -> float:
    return round(total * rng.random(), 2)

  non_deductible = rng.choice([0, 0, _amount(rng) / 100])
  non_taxable = rng.choice([0, 0, _amount(rng) / 100])
  adjustments: dict[str, object] = {"nonDeductibleExpenses": non_deductible, "nonTaxableIncome": non_taxable}
  if rng.random() < 0.7:
    adjustments["deficitCarryforward"] = rng.choice([0, 0, _amount(rng) / 100])
  if rng.random() < 0.4:
    adjustments |= {"financialWriteDowns": share(non_deductible) + rng.choice([0, 5000]), "dividends": share(non_taxable)}
  if rng.random() < 0.3:
    adjustments["items"] = [
      {"sourceKey": "account:3901", "included": rng.random() < 0.8, "amount": rng.choice([0, 1200.75])},
      {"sourceKey": "manual:non_deductible_expenses", "included": True, "amount": rng.choice([0, 0, 500])},
    ][: rng.choice([1, 2])]
  if rng.random() < 0.25:
    brought = _amount(rng) / 100
    row = {"broughtForward": brought, "amountBlockReduction": rng.choice([0, share(brought)]), "groupBlockReduction": rng.choice([0, share(brought)])}
    adjustments["lossRegister"] = {"row": rng.choice([None, row, row]), "overridden": rng.random() < 0.3}
  return {
    "period": _period(rng, id_, previous),
    "closed": [_row(a, *closed[a]) for a in sorted(closed)],
    "pre_closing": [_row(a, *pre[a]) for a in sorted(pre)],
    "adjustments": adjustments,
    "building": {
      "net": rng.choice([0, 0, 0, _amount(rng) / 100, -_amount(rng) / 100]),
      "lines": [],
      "warnings": rng.choice([[], [], ["Lager: ange skattemässig avskrivning"]]),
    },
  }


def declaration_cases() -> list[list[object]]:
  rng = random.Random(20261224)
  cases: list[list[object]] = []
  for _ in range(600):
    books = {"now": _books(rng, "now", "before" if rng.random() < 0.6 else None)}
    if books["now"]["period"]["previous_period_id"]:  # type: ignore[index]
      books["before"] = _books(rng, "before", None)
    settings = {
      "company_name": rng.choice(["Testbolaget AB", "Å#ngström\r\n& Söner AB", "B" * 260, "", None]),
      "org_number": rng.choice(["5560000001", "556677-8899", "769600-1234"]),
      "entity_type": rng.choice(["aktiebolag", "aktiebolag", "ekonomisk_forening"]),
      "address_line1": rng.choice(["Testgatan 1", "", None]),
      "postal_code": rng.choice(["111 22", "11122", None]),
      "city": rng.choice(["Stockholm", None]),
      "email": rng.choice(["test@example.com", "", None]),
    }
    other_years = [
      {"id": f"y{year}", "period_start": f"{year}-01-01", "period_end": f"{year}-12-31"} for year in rng.sample(range(2017, 2022), rng.randint(0, 3))
    ]
    if rng.random() < 0.2:
      other_years.append({"id": "broken", "period_start": "2018-07-01", "period_end": "2019-06-30"})
    sru_codes = {"1398": rng.choice(["7235", "9999", None]), "1305": rng.choice(["7230", None, None]), "1630": rng.choice(["7369", None])}
    cases.append([{"period_id": "now", "books": books, "other_years": other_years, "settings": settings, "sru_codes": sru_codes}])
  return cases


def record(export: str, cases: list[list[object]], name: str, tmp: Path) -> None:
  inputs = tmp / f"{name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  out = TAX / f"{name}.expected.json.gz"
  subprocess.run(["node", str(RUN), "parity:tax_ink2_oracle.ts", export, str(inputs), "--out", str(out)], check=True, env={**os.environ, "TZ": "UTC"})


def main() -> None:
  rng = random.Random(7)
  fields = ("7132", "7133", "7666", "7765", "7654", "7652", "7753", "7673")
  rows = [[{f: rng.choice([0, 1, 250]) for f in fields[:2]}, {f: rng.choice([0, 1, 250]) for f in fields[2:]}] for _ in range(60)]
  stamps: list[list[object]] = [
    [f"{2024 + m % 3}-{m:02d}-{d:02d}T{t}Z", _amount(rng) / 100 * rng.choice([1, -1])]
    for m in range(1, 13)
    for d in (1, 29 if m != 2 else 28, calendar.monthrange(2024 + m % 3, m)[1])
    for t in ("00:59:59", "12:00:00", "22:30:01", "23:59:59")
  ]
  stamps += [[f"{day}T{t}Z", 1033.54 + 1203.03 + 259.43] for day in ("2026-03-29", "2026-10-25") for t in ("00:59:59", "01:00:00", "02:00:00")]
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("tables", [[]], "ink2_tables", t)
    record("declaration", declaration_cases(), "ink2_declaration", t)
    record("displayRows", rows, "ink2_display_rows", t)
    record("sruStamps", stamps, "ink2_sru_stamps", t)


if __name__ == "__main__":
  main()
