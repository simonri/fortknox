"""Records buildVatSettlementProposal and restLeftToClear (reports.api.09) against Node (reports_vat_settlement_oracle.ts):

  docs/port/tools/parity/setup.sh                                     # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_reports_vat_settlement.py  # writes vat_{settlement,rest_left,settles_period}.expected.json.gz

Every ledger comes from a seeded generator, so a re-record against the same Accounted commit reproduces the file. All of them end
in 2025, so that no answer depends on the day it is recorded. A momsredovisning is generated in one of the two shapes the SQL
reads as one, which is stated to the in-memory company and found by the real SQL when the port runs on the same ledger.
"""

import json
import random
import subprocess
import tempfile
from collections import Counter
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/reports"
rng = random.Random(20261228)

YEARS = {2024: "f2024000-0000-4000-8000-000000000000", 2025: "f2025000-0000-4000-8000-000000000000", 2026: "f2026000-0000-4000-8000-000000000000"}
NAMES = {
  "1630": "Skattekonto",
  "1650": "Momsfordran",
  "1930": "Företagskonto",
  "2611": "Utgående moms 25 %",
  "2614": "Utgående moms omvänd skattskyldighet",
  "2641": "Ingående moms",
  "2645": "Beräknad ingående moms",
  "2650": "Redovisningskonto för moms",
  "3001": "Försäljning",
  "3740": "Öres- och kronutjämning",
  "4010": "Inköp",
  "4535": "Inköp av tjänster från EU",
}
OUTPUT, INPUT = ("2611", "2614"), ("2641", "2645")

type Amounts = dict[str, int]  # öre, debit positive


class Company:
  def __init__(self, cadence: str) -> None:
    self.cadence = cadence
    self.entries: list[dict[str, Any]] = []
    self.shaped: list[str] = []
    self.moms: list[tuple[date, Amounts]] = []  # What the declarations read.
    self.balances: Counter[str] = Counter()

  def book(self, day: date, amounts: Amounts, *, settlement: bool = False, **columns: Any) -> str:
    number = len(self.entries) + 1
    entry_id = f"e0000000-0000-4000-8000-{number:012d}"
    gap = -sum(amounts.values())
    balanced = {**amounts, **({"1930": amounts.get("1930", 0) + gap} if gap else {})}
    self.entries.append(
      {
        "id": entry_id,
        "entry_date": day.isoformat(),
        "voucher_number": number,
        "description": "Verifikat",
        "source_type": "manual",
        "fiscal_period_id": YEARS[day.year],
        "lines": [
          {"account_number": account, "debit": max(ore, 0) / 100, "credit": max(-ore, 0) / 100} for account, ore in balanced.items() if ore
        ],
        **columns,
      }
    )
    self.balances.update({account: ore for account, ore in balanced.items()})
    if not settlement:
      self.moms.append((day, {account: ore for account, ore in amounts.items() if account in OUTPUT + INPUT}))
    elif columns.get("source_type") != "vat_settlement":
      self.shaped.append(entry_id)
    return entry_id

  def owed(self, start: date, end: date) -> Counter[str]:
    """The period's balance per moms account, debit positive."""
    total: Counter[str] = Counter()
    for day, amounts in self.moms:
      if start <= day <= end:
        total.update(amounts)
    return Counter({account: ore for account, ore in total.items() if ore})

  def settle(self, day: date, owed: Counter[str], text: str) -> None:
    """A momsredovisning that clears `owed`: at öre or whole kronor, on 2650/1650 or straight against the skattekonto."""
    amounts = {account: -ore for account, ore in owed.items() if ore}
    if not amounts:
      return
    net = sum(amounts.values())  # Positive: moms att betala.
    filed = sum(int(ore / 100) * 100 for account, ore in amounts.items() if account in OUTPUT + INPUT)
    how = rng.choice(["app", "tagged", "manual", "manual", "ore", "skattekonto", "always 2650"])
    if how in ("skattekonto", "ore") or abs(filed) < 100:
      amounts["1630" if how == "skattekonto" else "2650" if net > 0 else "1650"] = -net
    else:
      amounts["2650" if filed > 0 or how == "always 2650" else "1650"] = -filed
      amounts["3740"] = filed - net
    tagged = {"source_type": "vat_settlement", "description": text if how == "app" else "Moms"} if how in ("app", "tagged") else {"description": "Moms"}
    settled = {account: ore for account, ore in amounts.items() if ore}
    if not tagged.get("source_type") and not {"2650", "1650", "1630"} & settled.keys():
      return  # No net to move: neither shape.
    if rng.random() < 0.06:
      cancelled = self.book(day, settled, settlement=True, **{**tagged, "status": "reversed"})
      self.book(day, {account: -ore for account, ore in settled.items()}, settlement=True, source_type="storno", reverses_id=cancelled)
      return
    self.book(day, settled, settlement=True, **{**tagged, **({"status": "draft"} if rng.random() < 0.05 and how in ("app", "tagged") else {})})
    net_account = next((account for account in ("2650", "1650") if account in settled), None)
    if net_account and rng.random() < 0.3 and day + timedelta(40) <= date(2025, 12, 31):
      moved = -settled[net_account]
      paid = {net_account: moved, "1630": -moved}
      self.book(day + timedelta(rng.randint(1, 40)), paid)


def ore_amount(sign: int = 1) -> int:
  return sign * rng.choice([rng.randint(1, 500) * 10000, rng.randint(100, 5_000_000), 40_000])


def business(company: Company, day: date) -> None:
  base = ore_amount()
  tax = round(base / 4)
  kind = rng.choice(["sale", "sale", "sale", "purchase", "purchase", "eu", "credit note", "supplier credit note"])
  amounts: Amounts = {
    "sale": {"2611": -tax, "3001": -base},
    "purchase": {"4010": base, "2641": tax},
    "eu": {"4535": base, "2614": -tax, "2645": tax},
    "credit note": {"2611": tax, "3001": base},
    "supplier credit note": {"4010": -base, "2641": -tax},
  }[kind]
  company.book(day, amounts)


def periods_of(cadence: str) -> list[tuple[int, int, date, date, str]]:
  months = {"monthly": 1, "quarterly": 3, "yearly": 12}[cadence]
  out = []
  for year in (2024, 2025):
    for number in range(1, 12 // months + 1):
      end_month = number * months
      following = date(year + end_month // 12, end_month % 12 + 1, 1)
      label = {"monthly": "", "quarterly": f"Kvartal {number} {year}", "yearly": f"Helår {year}"}[cadence]
      out.append((year, number, date(year, end_month - months + 1, 1), following - timedelta(1), f"Momsredovisning {label}"))
  return out


def days_in(start: date, end: date, count: int) -> list[date]:
  return sorted(start + timedelta(rng.randint(0, (end - start).days)) for _ in range(count))


def case() -> list[Any]:
  cadence = rng.choice(["quarterly", "quarterly", "quarterly", "yearly", "monthly"])
  company = Company(cadence)
  periods = periods_of(cadence)
  if cadence != "yearly":
    first = rng.randint(1, len(periods) - 3)
    periods = periods[first : first + 3]
  opening = rng.random() < 0.7
  same = ore_amount() if rng.random() < 0.15 else None
  todo: list[tuple[date, Callable[[], None]]] = []

  for _, _, start, end, label in periods:
    for day in days_in(start, end, rng.randint(1, 4)):
      if same is None:
        todo.append((day, lambda day=day: business(company, day)))
    if same is not None:
      todo.append((start, lambda start=start: company.book(start, {"2611": -round(same / 4), "3001": -same})))
    late = min(end + timedelta(rng.randint(1, 60)), date(2025, 12, 31))
    how = rng.choice(["none", "own", "own", "own early", "late", "late", "split", "over", "difference"])
    span = (start, end)
    if how == "own":
      todo.append((end, lambda span=span, end=end, label=label: company.settle(end, company.owed(*span), label)))
    if how == "own early":
      # Then more is booked in the period.
      middle = days_in(start, end, 1)[0]
      todo.append((middle, lambda span=span, middle=middle, label=label: company.settle(middle, company.owed(*span), label)))
      todo.append((end, lambda end=end: business(company, end)))
    if how == "late" and late > end:
      todo.append((late, lambda span=span, late=late, label=label: company.settle(late, company.owed(*span), label)))
    if how == "split":

      def split(accounts: tuple[str, ...], span: Any = span, end: date = end, label: str = label) -> None:
        owed = company.owed(*span)
        company.settle(end, Counter({account: ore for account, ore in owed.items() if account in accounts}), label)

      todo.append((end, lambda split=split: split(OUTPUT)))
      if rng.random() < 0.6:
        todo.append((end, lambda split=split: split(INPUT)))
    if how == "over":
      # Everything standing on the accounts, what was carried in included.
      todo.append((end, lambda end=end, label=label: company.settle(end, company.owed(date(2024, 1, 1), end), label)))
    if how == "difference":
      # A corrected older declaration: what the period before left on one account.
      middle = days_in(start, end, 1)[0]
      before = (date(2024, 1, 1), start - timedelta(1))

      def difference(before: Any = before, middle: date = middle) -> None:
        owed = company.owed(*before)
        account = next(iter(owed), None)
        if account:
          company.settle(middle, Counter({account: owed[account]}), "")

      todo.append((middle, difference))

  carried = False
  for day, act in sorted(todo, key=lambda planned: planned[0]):
    if day.year == 2025 and not carried and opening:
      carried = True
      brought = {account: ore for account, ore in company.balances.items() if ore and account[0] in "12" and account != "1930"}
      if brought:
        company.moms, before = [], company.moms
        company.book(date(2025, 1, 1), brought, source_type="opening_balance", description="Ingående balans", settlement=True)
        company.shaped.pop()
        company.moms = before
    act()

  closed = rng.random() < 0.35
  fiscal_periods = [
    {
      "id": period_id,
      "period_start": f"{year}-01-01",
      "period_end": f"{year}-12-31",
      "is_closed": closed and year == 2024,
      "locked_at": "2025-05-01T00:00:00+00:00" if closed and year == 2024 else None,
      "opening_balance_entry_id": next((e["id"] for e in company.entries if e["source_type"] == "opening_balance"), None) if year == 2025 else None,
    }
    for year, period_id in YEARS.items()
  ]
  ledger = {
    "fiscalPeriods": fiscal_periods,
    "chart": [{"account_number": number, "account_name": name, "account_class": int(number[0])} for number, name in NAMES.items()],
    "entries": company.entries,
    "shaped": company.shaped,
    "lockedThrough": rng.choice([None, None, None, "2024-12-31", "2025-06-30"]),
  }
  return [ledger, [[cadence, year, number] for year, number, *_ in periods]]


def rest_case() -> list[Any]:
  def amount() -> float:
    return rng.choice([0, 0, 250, -250, 100.4, -0.4, 0.99, -1, 1, 0.01, rng.randint(-60000, 60000) / 100])

  rows = []
  for _ in range(rng.randint(1, 4)):
    balance = amount()
    cleared = rng.choice([amount(), balance, -balance, round(balance * 2, 2), round(balance + 0.5, 2), round(balance - 1, 2)])
    rows.append({"balance": balance, "cleared": cleared, "carried": rng.choice([0, 0, amount(), -balance]), "natural": rng.choice([1, 1, -1, -1, 0])})
  return [rows]


def settles_case(number: int) -> list[Any]:
  """A verifikat and a period whose amounts are the same, a krona apart or about one."""

  def pair() -> tuple[float, float]:
    ore = rng.randint(-30_000 if number % 2 else -5_000_000, 30_000 if number % 2 else 5_000_000)
    return ore / 100, (ore + rng.choice([0, 50, 99, 100, 100, 100, -100, -100, -100, 101])) / 100

  (cleared, owed), (net, filed) = pair(), pair()
  return [{"cleared": cleared, "net": net}, {"cleared": owed, "filed_net": filed}]


def record(function: str, cases: list[list[Any]], name: str) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": case} for case in cases]}, ensure_ascii=False))
    command = ["node", str(HERE / "run.mjs"), "parity:reports_vat_settlement_oracle.ts", function, str(inputs), "--out", str(OUT / name)]
    # vat-settlement-booking.ts imports server-only modules.
    subprocess.run([*command, "--conditions", "react-server"], check=True)


def main() -> None:
  record("settlementProposals", [case() for _ in range(160)], "vat_settlement.expected.json.gz")
  record("restLeft", [rest_case() for _ in range(1500)], "vat_rest_left.expected.json.gz")
  known = [[{"cleared": 4.1, "net": 3}, {"cleared": 3.1, "filed_net": 3}], [{"cleared": 256.09, "net": 32.98}, {"cleared": 255.09, "filed_net": 31.98}]]
  record("settles", [*known, *(settles_case(n) for n in range(4000))], "vat_settles_period.expected.json.gz")


if __name__ == "__main__":
  main()
