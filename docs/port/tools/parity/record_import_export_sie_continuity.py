"""Record import_export.api.20's parity fixtures from Accounted (PLAN 6.2).

  docs/port/tools/parity/setup.sh                                            # once: the Accounted copy
  python3 -I docs/port/tools/parity/record_import_export_sie_continuity.py   # writes the fixtures below

| Fixture (under import_export/) | TS (src/lib/)                        | Python (api.)                    |
| ------------------------------ | ------------------------------------ | -------------------------------- |
| sie_continuity                 | import/sie-continuity.ts             | sie.continuity                   |
| stored_opening_balances        | import/sie-continuity.ts             | sie.continuity                   |
| file_result_transfer           | import/sie-result-transfer.ts        | sie.result_transfer              |
| result_transfer_notice         | import/sie-result-transfer.ts        | sie.result_transfer              |
| sie_append_group               | import/sie-append.ts                 | sie.append                       |
| sie_append_plan_refusal        | import/sie-append.ts                 | sie.append                       |
| sie_amounts_without_target     | import/sie-amounts-without-target.ts | sie.amounts_without_target       |
| resolve_invoice_settlement     | providers/settlement.ts              | migration_providers.settlement   |

Deterministic: a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import itertools
import json
import random
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/import_export"
ORACLE = "parity:import_export_sie_continuity_oracle.ts"
YEAR = {"start": "2025-01-01", "end": "2025-12-31"}
# Balance sheet, equity, result and source-system accounts, and sub-accounts BAS does not list.
ACCOUNTS = ["1220", "1510", "1730", "1930", "1931", "19301", "2010", "2019", "2081", "2091", "2098", "2099", "2440", "2611", "2990", "3001", "5010", "0099"]
ODD_AMOUNTS = [0, 0.004, 0.005, -0.005, 1.005, -1.005, 10.075, 0.1 + 0.2, 1 / 3, 1234567.89, -0.01]


def _amount(rng: random.Random) -> float:
  return rng.choice(ODD_AMOUNTS) if rng.random() < 0.15 else round(rng.uniform(-90000, 90000), 2)


def _mapped(rng: random.Random, accounts: list[str]) -> list[list[str]]:
  return [[account, "" if roll < 0.08 else rng.choice(ACCOUNTS) if roll < 0.16 else account] for account in accounts if (roll := rng.random()) < 0.95]


def _balances(accounts: list[str], amounts: dict[str, float], year: int) -> list[dict[str, Any]]:
  return [{"account": account, "amount": amounts[account], "yearIndex": year} for account in accounts if account in amounts]


def _continuity(rng: random.Random) -> list[Any]:
  accounts = rng.sample(ACCOUNTS, rng.randint(1, 12))
  mapped = _mapped(rng, accounts)
  closed = {account: _amount(rng) for account in accounts if rng.random() < 0.9}
  opened = {account: _amount(rng) if rng.random() < 0.25 else amount for account, amount in closed.items() if rng.random() < 0.9}
  previous = _balances(accounts, closed, -1)
  shape = rng.random()
  if shape < 0.15:
    # A previous year on accounts without a target alone: every account of the books closes at zero in the file.
    previous = [{"account": "1999", "amount": rng.choice([5, -120.5, 0.005]), "yearIndex": -1}]
  elif shape < 0.22:
    previous = rng.choice([[], [{**balance, "amount": 0.004} for balance in previous]])
  opening = _balances(accounts, opened, 0)
  if opening and rng.random() < 0.1:
    opening.append({**rng.choice(opening), "amount": _amount(rng)})

  # What the books open on: the file's previous closing, its opening, nothing, or something else.
  source = rng.choices([previous, opening, []], [6, 2, 1])[0]
  targets = dict(mapped)
  sums: dict[str, float] = {}
  for balance in source:
    if target := targets.get(balance["account"]):
      sums[target] = round(sums.get(target, 0) + balance["amount"], 2)
  if sums and rng.random() < 0.2:
    sums[rng.choice(list(sums))] = _amount(rng)
  books = [[account, {"debit": max(amount, 0) + (gross := rng.choice([0, 0, 250.25])), "credit": max(-amount, 0) + gross}] for account, amount in sums.items()]
  told = {
    "carriedForward": rng.random() < 0.7,
    "missingYears": rng.choice([[], [], [{"from": "2023-01-01", "to": "2023-12-31"}], [{"from": "2022-07-01", "to": "2023-06-30"}, {"from": "2026-01-01", "to": "2026-12-31"}]]),
    "noVouchers": rng.random() < 0.3,
    **rng.choice([{}, {"bookedOpeningBalance": {"entryId": "entry-1", "voucher": "A1"}}]),
  }
  return [{"opening": opening, "closing": [*previous, *_balances(accounts, opened, 0)]}, books, mapped, told, YEAR]


def _stored(rng: random.Random) -> list[Any]:
  def row() -> dict[str, Any]:
    stated = {"account": rng.choice(["1930", "2440", 1930, None]), "amount": rng.choice([100, -1.005, "12.5", " 7 ", "", "abc", None]), "yearIndex": rng.choice([0, -1])}
    return {key: value for key, value in stated.items() if rng.random() < 0.9}

  return [rng.choice([None, "rows", {"account": "1930"}]) if rng.random() < 0.05 else [row() for _ in range(rng.randint(0, 5))]]


def _result_transfer(rng: random.Random) -> list[Any]:
  moved = _amount(rng) or 100
  others = [("2098", -moved), ("2091", -moved), ("2091", -moved + rng.choice([0.01, -0.01, 0.004])), ("2099", -moved), ("1930", -moved), ("2098", moved)]
  rows = [("2099" if rng.random() < 0.9 else "2098", moved), rng.choices(others, [4, 4, 2, 1, 1, 1])[0]]
  if rng.random() < 0.15:
    rows = rng.choice([[], rows[:1], [*rows, ("1510", 1.5)]])
  rng.shuffle(rows)
  differences = [{"account": account, "file": 0, "books": amount, "difference": amount} for account, amount in rows]
  return [differences, rng.choice([{"result": "2099", "carry": "2098", "retained": "2091"}, {"result": "2069", "carry": "2068", "retained": "2067"}])]


def _transfer_notice(rng: random.Random) -> list[Any]:
  to = rng.choice(["2098", "2091"])
  return [{"entryId": "entry-1", "voucher": f"A{rng.randint(1, 900)}", "date": "2025-01-01", "from": "2099", "to": to, "amount": abs(_amount(rng))}]


def _append_group(rng: random.Random, size: int) -> list[Any]:
  # Lean each group toward one outcome, so the lists of a refusal pass the 10 it names and the 200 it details.
  verdict_weights = rng.choice([[2, 2, 2, 4], [1, 9, 1, 1], [1, 0, 0, 9], [8, 0, 2, 0], [8, 0, 0, 0]])
  balanced = rng.choice([0.95, 0.5, 0.1])
  entries, verdicts, vouchers = [], [], []
  for ordinal in range(size):
    series = rng.choice(["A", "A", "K", "L", ""])
    entry = {
      "sourceOrdinal": ordinal,
      "sourceId": f"{series}{ordinal + 1}" if series else f"#{ordinal + 1}",
      "series": series or "B",
      "lines": [{"account_number": "1930", "debit_amount": 100, "credit_amount": 0}],
    }
    if rng.random() < 0.2:
      entry["numberGap"] = {"count": 1, "explanation": "SIE-import: A1 bokfördes inte."}
    entries.append(entry)
    verdict = rng.choices(["present", "conflict", "possible_duplicate", "new"], verdict_weights)[0]
    matched = None if verdict == "new" else rng.choice([entry["sourceId"], f"B{ordinal}", None])
    if rng.random() < 0.999:
      verdicts.append({"sourceOrdinal": ordinal, "verdict": verdict, "entryId": None, "voucher": matched})
    lines = [{"account": rng.choice(["1930", "3001", "2611", "9999", "8888"]), "amount": _amount(rng)} for _ in range(rng.randint(1, 4))]
    if rng.random() < balanced:
      lines = [*lines, *({**line, "amount": -line["amount"]} for line in lines)]
    vouchers.append({"lines": lines})
  options: dict[str, Any] = {}
  if rng.random() < 0.6:
    options["includePossibleDuplicates"] = rng.random() < 0.5
  if rng.random() < 0.6:
    options["seriesMap"] = rng.choice([{}, {"K": "A"}, {"K": "", "L": "L", "B": "M"}])
  reasons = ["unmapped", "empty", "unbalanced", "zero_lines", "single_line"]
  skipped = [{"voucherId": f"S{number}", "date": "2025-03-01", "description": "", "reason": rng.choice(reasons)} for number in range(rng.choice([0, 0, 3, 30]))]
  return [entries, verdicts, vouchers, [["1930", "1930"], ["3001", "3001"], ["2611", "2610"], ["9999", ""]], options, skipped]


def _plan_refusal(rng: random.Random) -> list[Any]:
  day = f"2025-{rng.randint(1, 12):02}-{rng.randint(1, 28):02}"
  lock = rng.choice([None, day, "2025-06-30", "2024-12-31"])
  opening = [{"account": account, "amount": _amount(rng)} for account in sorted(rng.sample(ACCOUNTS, rng.randint(1, 16)))]
  rate = rng.choice([1, 0.5, 0])
  opens_on = [(row["account"], row["amount"] if rng.random() < rate else _amount(rng)) for row in opening]
  books = [{"account_number": account, "debit": max(round(amount, 2), 0), "credit": max(-round(amount, 2), 0)} for account, amount in opens_on]
  return [opening, books, lock, day]


def _without_target(rng: random.Random) -> list[Any]:
  accounts = rng.sample(ACCOUNTS, rng.randint(3, len(ACCOUNTS)))
  lines = ["#FLAGGA 0", "#SIETYP 4", "#RAR 0 20250101 20251231", "#RAR -1 20240101 20241231"]
  lines += [f'#KONTO {account} "Konto {account}"' for account in accounts if rng.random() < 0.8]
  year = rng.choice(["#IB 0", "#IB 0", "#UB -1", ""])
  lines += [f"{year} {account} {rng.choice([_amount(rng), 0]):.2f}" for account in accounts if year and rng.random() < 0.6]
  for number in range(rng.randint(0, 6)):
    lines += [f'#VER {rng.choice(["A", "K", chr(34) * 2])} {rng.choice([number + 1, chr(34) * 2])} 202503{number + 10} "Text"', "{"]
    rows = [(rng.choice(accounts), rng.choice(["{}", '{"1" "K1"}', '{"6" "P1"}']), _amount(rng)) for _ in range(rng.randint(1, 3))]
    if rng.random() < 0.7:
      # Nets to zero per account, on the same object or on another one.
      rows = [*rows, *((account, objects if rng.random() < 0.7 else "{}", -amount) for account, objects, amount in rows)]
    lines += [f"#TRANS {account} {objects} {amount:.2f}" for account, objects, amount in rows]
    lines.append("}")
  rate = rng.choice([0, 0.3, 0.9])
  mapped = [account for account in accounts if rng.random() < rate]
  return ["\n".join(lines), mapped, {"importTransactions": rng.random() < 0.8, "importOpeningBalances": rng.random() < 0.8}]


def _settlements() -> list[list[Any]]:
  states = ["draft", "sent", "booked", "paid", "overdue", "cancelled", "credited"]
  totals = [0, 100, 1249.5, 0.01, 1.005, 0.1 + 0.2, -250]
  balances = [0, 0.004, 0.005, -0.004, 0.01, 1.005, 50, 100, 1249.49, 1249.5, 2000, -5]
  cases: list[list[Any]] = []
  for paid, source, state, total, balance in itertools.product([True, False], [None, "enum", "balance"], states, totals, balances):
    status: dict[str, Any] = {"paid": paid, "balance": {"value": balance, "currencyCode": "SEK"}}
    if source:
      status["source"] = source
    if (day := [None, "2025-02-03", ""][len(cases) % 3]) is not None:
      status["lastPaymentDate"] = day
    cases.append([status, state, total])
  return cases


def _record(name: str, module: str, export: str, cases: list[list[Any]]) -> None:
  with tempfile.TemporaryDirectory() as folder:
    fixture = Path(folder) / f"{name}.json"
    fixture.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
    subprocess.run(["node", str(HERE / "run.mjs"), module, export, str(fixture), "--out", str(OUT / f"{name}.expected.json.gz"), "--conditions", "react-server"], check=True)


def main() -> None:
  def seeded(count: int, case: Callable[[random.Random], list[Any]]) -> list[list[Any]]:
    rng = random.Random(20261229)
    return [case(rng) for _ in range(count)]

  _record("sie_continuity", ORACLE, "continuity", seeded(1500, _continuity))
  _record("stored_opening_balances", ORACLE, "stored", seeded(200, _stored))
  _record("file_result_transfer", ORACLE, "resultTransfer", seeded(400, _result_transfer))
  _record("result_transfer_notice", ORACLE, "transferNotice", seeded(60, _transfer_notice))
  _record("sie_append_group", ORACLE, "appendGroup", seeded(300, lambda rng: _append_group(rng, rng.choices([rng.randint(0, 12), 40, 450], [90, 8, 2])[0])))
  _record("sie_append_plan_refusal", ORACLE, "planRefusal", seeded(200, _plan_refusal))
  _record("sie_amounts_without_target", ORACLE, "withoutTarget", seeded(600, _without_target))
  _record("resolve_invoice_settlement", "src/lib/providers/settlement.ts", "resolveInvoiceSettlement", _settlements())


if __name__ == "__main__":
  main()
