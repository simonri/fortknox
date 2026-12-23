"""Re-record banking.api.02's bulk-book parity fixture from Accounted (PLAN §6.2, the samlingsverifikat lines).

  docs/port/tools/parity/setup.sh                                  # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_banking_bulk_book.py      # writes bulk_book_{lines,bank_net}.expected.json.gz

Covers, through banking_bulk_book_oracle.ts (bulkBookTransactions' own statements past its reads): the manual_lines
path (roundOre of the amounts around .xx5 ties and three-decimal input, line_description present or not, the per-line
bag merged over default_dimensions, which tag the business lines only, by the rows' ledgers), the template path in both modes (sum_per_account at roundOre of the |amount| sum
taken in doubles, one_line_per_tx at each |amount|; VAT lines on ordinary and reverse-charge accounts, settlement and
business lines with ratios that drop a line to zero or go negative; the '<label>: <txTag>' line_description from
description.slice(0, 40).trim() over empty, blank, long, surrogate-cut and JS-whitespace-edged descriptions, labels
missing, empty or set), and the dry-run preview (tx_sum / tx_sum_abs summed in doubles, mixed signs, link_existing,
force, the rows' dates, direction and first counterparty text). bulk_book_bank_net is bankNetMismatch: rows on one or
several ledgers against lines that match, miss, split wrongly or transfer. The inputs are seeded, so a re-record against
the same Accounted commit reproduces the file byte for byte.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
BANKING = HERE.parents[3] / "services/api/src/api/tests/parity/banking"
ORACLE = "parity:banking_bulk_book_oracle.ts"
SEED = 20261118

DESCRIPTIONS = [
  None,
  "",
  "   ",
  "Swish Kund AB",
  "KORTKÖP 2611 ICA NÄRA SÖDERMALM STOCKHOLM SE 1234",  # longer than 40
  "  Bankgiro 5050-1055 betalning från kund  ",
  "x" * 39 + "\U0001f600tail",  # the surrogate pair cut at 40
  "y" * 38 + "\U0001f600",
  "\u001cFS-edged\u001c",  # Python's str.strip() strips it, JS trim does not
  "﻿BOM-edged﻿",  # JS trim strips it, Python's str.strip() does not
  " nbsp　",
  "Hyra\nmaj",
  "a" * 40 + "   trailing past the cut",
  "a" * 37 + "   " + "b",
]

LABELS = ["Intäkt", "Utgående moms", "", None, "Bank", "Kostnad  ", "  "]
BAGS = [None, {}, {"1": "KS1"}, {"6": " P1 "}, {"1": "KS2", "6": "P9"}]


def _amount(rng: random.Random) -> float:
  kind = rng.randrange(7)
  if kind == 0:
    return rng.randint(1, 10**6) / 100
  if kind == 1:
    return rng.choice((0.1, 0.2, 0.7, 0.3, 1.1, 2.2))
  if kind == 2:
    return rng.choice((1.005, 2.675, 10.075, 0.015, 99.995, 0.005, 1234.565))
  if kind == 3:
    return float(rng.randint(1, 50000))
  if kind == 4:
    return rng.randint(1, 10**5) / 1000
  if kind == 5:
    return rng.choice((33.33, 66.67, 1000.01, 0.01))
  return rng.randint(1, 10**8) / 100


def _txs(rng: random.Random, signs: str) -> list[dict[str, object]]:
  n = rng.choice((1, 1, 2, 3, 5, 8, 12))
  out = []
  for i in range(n):
    amount = _amount(rng)
    if signs == "expense" or (signs == "mixed" and rng.random() < 0.5):
      amount = -amount
    out.append({"id": f"00000000-0000-4000-8000-{i:012d}", "amount": amount, "description": rng.choice(DESCRIPTIONS)})
  dates = random.Random(rng.random())
  for row in out:
    row["date"] = dates.choice(("2026-05-30", "2026-05-30", "2026-05-29", "2026-06-02"))
    row["merchant_name"] = dates.choice((None, None, *DESCRIPTIONS))
  return out


def _template_line(rng: random.Random) -> dict[str, object]:
  kind = rng.choice(("business", "business", "vat", "settlement"))
  line: dict[str, object] = {"side": rng.choice(("debit", "credit")), "type": kind}
  if kind == "vat":
    line["account"] = rng.choice(("2611", "2621", "2631", "2641", "2614", "2645", "2624"))
    rate = rng.choice((0.25, 0.12, 0.06, 0, None))
    if rate is not None:
      line["vat_rate"] = rate
  else:
    line["account"] = rng.choice(("1930", "3001", "4010", "5010", "6110", "2440", "1510"))
    ratio = rng.choice((None, None, 1, 0.5, 0.8, 0.2, 1 / 3, 0, -1, 0.001, 1.25))
    if ratio is not None:
      line["ratio"] = ratio
  label = rng.choice(LABELS)
  if label is not None:
    line["label"] = label
  return line


def _manual_lines(rng: random.Random) -> list[dict[str, object]]:
  lines = []
  for _ in range(rng.choice((2, 2, 3, 4))):
    amount = _amount(rng)
    debit = rng.random() < 0.5
    line: dict[str, object] = {
      "account_number": rng.choice(("1930", "3001", "2611", "4010", "6110")),
      "debit_amount": amount if debit else rng.choice((0, 0, 0.004)),
      "credit_amount": 0 if debit else amount,
      "currency": "SEK",
    }
    if rng.random() < 0.6:
      line["line_description"] = rng.choice(("Försäljning", "Moms", "", "Bank"))
    bag = rng.choice(BAGS)
    if bag is not None:
      line["dimensions"] = bag
    lines.append(line)
  return lines


def _case(rng: random.Random) -> list[object]:
  path = rng.choice(("manual", "template", "template", "template", "existing", "none"))
  body: dict[str, object] = {}
  txs = _txs(rng, rng.choice(("income", "expense", "mixed")))
  body["tx_ids"] = [t["id"] for t in txs]
  template_lines: list[dict[str, object]] | None = None
  if path == "manual":
    body["manual_lines"] = _manual_lines(rng)
    body["entry_description"] = rng.choice(("Samlingsverifikat", "Dagskassa 2026-05-30"))
  elif path == "template":
    body["template_id"] = "44444444-4444-4444-8444-444444444444"
    body["mode"] = rng.choice(("sum_per_account", "one_line_per_tx"))
    body["entry_description"] = "Samlingsverifikat"
    template_lines = None if rng.random() < 0.05 else [_template_line(rng) for _ in range(rng.choice((1, 2, 3, 4)))]
  elif path == "existing":
    body["existing_journal_entry_id"] = "55555555-5555-4555-8555-555555555555"
  bag = rng.choice(BAGS)
  if bag is not None:
    body["default_dimensions"] = bag
  force = rng.choice((None, None, True, False))
  if force is not None:
    body["force"] = force
  extra = random.Random(rng.random())
  for line in template_lines or []:
    if (own := extra.choice(BAGS)) is not None:
      line["dimensions"] = own
  return [body, txs, template_lines, "2026-05-30" if path == "existing" else None, extra.choice((["1930"], ["1930"], ["1686"], ["6110", "1930"]))]


def _bank_net_case(rng: random.Random) -> list[object]:
  ledgers = rng.choice((["1930"], ["1930"], ["1930", "1931"], ["1930", "1686"], ["1686"], ["2820", "1930"]))
  rows = [{"ledger": rng.choice(ledgers), "amount": _amount(rng) * rng.choice((1, -1))} for _ in range(rng.choice((1, 1, 2, 3)))]
  lines: list[dict[str, object]] = []

  def add(account: str, signed: float) -> None:
    value: object = abs(signed)
    if rng.random() < 0.3:
      value = str(value)
    lines.append({"account_number": account, "debit_amount": value if signed > 0 else 0, "credit_amount": 0 if signed > 0 else value})

  for row in rows:
    ledger = str(row["ledger"]) if rng.random() < 0.8 else rng.choice(("1930", "1931", "1686", "1940"))
    amount = float(row["amount"]) + rng.choice((0, 0, 0, 0, 0.004, 0.005, 0.01, -100))  # type: ignore[arg-type]
    add(ledger, amount)
    add(rng.choice(("6570", "3001", "1931", "1940", "1686", "2820")), -amount)
  return [rows, lines]


def main() -> None:
  rng = random.Random(SEED)
  BANKING.mkdir(parents=True, exist_ok=True)
  cases = [_case(rng) for _ in range(1500)]
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": [{"args": args} for args in cases]}, f, ensure_ascii=False)
  subprocess.run(["node", str(RUN), ORACLE, "bulkBook", f.name, "--out", str(BANKING / "bulk_book_lines.expected.json.gz")], check=True)
  net_cases = [_bank_net_case(rng) for _ in range(1000)]
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": [{"args": args} for args in net_cases]}, f, ensure_ascii=False)
  subprocess.run(
    ["node", str(RUN), ORACLE, "bankNetMismatch", f.name, "--out", str(BANKING / "bulk_book_bank_net.expected.json.gz")],
    check=True,
  )


if __name__ == "__main__":
  main()
