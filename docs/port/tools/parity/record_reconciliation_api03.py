"""Record the reconciliation.api.03 parity fixture from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_reconciliation_api03.py

Fixture, under services/api/src/api/tests/parity/reconciliation/:
- skattekonto_ledger.expected.json.gz: reconciliation_oracle.ts#skattekontoLedger (the real
  getSkattekontoReconciliationStatus over in-memory tables), against api.reconciliation.skattekonto_reconciliation's
  net_ledger_lines (the per-entry 1630 nets listed as unmatched_ledger), with
  gl_balance.net_debit_minus_credit for the balance before the start, less the linked row's own amount. Each case is one Skatteverket row linking a
  verifikat dated before it, and up to eight other verifikat (posted or reversed, before and after the row, some
  dated after the cut-off or drafts) with one to four grid or 3-decimal lines on 1630 and lines on other accounts, so
  the nets are double sums of sub-öre amounts (637.88 and -612.845 net 25.03 in Node; the exact 25.035 gives 25.04).

Deterministic: a re-record against the same Accounted commit reproduces the file byte for byte.
"""

import json
import os
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
RUN = HERE / "run.mjs"
OUT = ROOT / "services/api/src/api/tests/parity/reconciliation"
COMPANY = "company-1"
TODAY = "2026-08-20"
ROW_DATE = "2026-03-01"


def head(eid: str, entry_date: str, status: str = "posted", number: int = 1) -> dict[str, Any]:
  return {
    "id": eid,
    "company_id": COMPANY,
    "entry_date": entry_date,
    "status": status,
    "source_type": "manual",
    "voucher_series": "A",
    "voucher_number": number,
    "description": f"Verifikat {eid}",
    "reverses_id": None,
    "reversed_by_id": None,
  }


def line(lid: str, eid: str, movement: Any, account: str = "1630") -> dict[str, Any]:
  debit, credit = (movement, 0) if movement >= 0 else (0, -movement)
  return {"id": lid, "journal_entry_id": eid, "account_number": account, "debit_amount": debit, "credit_amount": credit}


def tables(entries: list[dict[str, Any]], lines: list[dict[str, Any]], linked: str) -> dict[str, Any]:
  return {
    "extension_data": [],
    "fiscal_periods": [],
    "journal_entries": entries,
    "journal_entry_lines": sorted(lines, key=lambda ln: ln["id"]),
    "skattekonto_transactions": [
      {
        "id": "row-1",
        "company_id": COMPANY,
        "transaktionsdatum": ROW_DATE,
        "forfallodatum": None,
        "transaktionstext": "Inbetalning",
        "belopp_skatteverket": 100,
        "status": "booked",
        "journal_entry_id": linked,
        "suggested_journal_entry_id": None,
        "is_ignored": False,
      }
    ],
  }


def amt(rng: random.Random, top: float = 5000) -> float:
  """A grid or 3-decimal amount (journal_entry_lines amounts are unbounded numeric)."""
  return round(rng.uniform(0.001, top), rng.choice((2, 3, 3)))


def hand_cases() -> list[list[object]]:
  pre = head("pre", "2026-02-20")
  return [
    [tables([pre, head("e1", "2026-04-01", number=2)], [line("l1", "pre", 100), line("l2", "e1", 637.88), line("l3", "e1", -612.845)], "pre"), TODAY],
    [
      tables(
        [pre, head("e1", "2026-04-01", number=2), head("old", "2026-01-10", number=3)],
        [line("l1", "pre", 637.88), line("l2", "pre", -612.845), line("l3", "e1", -34.049), line("l4", "e1", 58.844), line("l5", "e1", -44.369)]
        + [line("l6", "e1", 59.069), line("l7", "old", 0.004), line("l8", "old", 0.003)],
        "pre",
      ),
      TODAY,
    ],
  ]


def random_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  for _ in range(400):
    entries = [head("pre", f"2026-02-{rng.randint(1, 28):02d}")]
    lines: list[dict[str, Any]] = []
    for j in range(rng.randint(1, 4)):
      lines.append(line(f"lpre{j}", "pre", amt(rng) * rng.choice((1, -1))))
    for k in range(rng.randint(0, 8)):
      eid = f"e{k}"
      month = rng.choice(("01", "02", "03", "04", "06", "08", "09"))
      entries.append(head(eid, f"2026-{month}-{rng.randint(1, 28):02d}", status=rng.choices(("posted", "reversed", "draft"), (8, 1, 1))[0], number=k + 2))
      for j in range(rng.randint(1, 4)):
        lines.append(line(f"l{k}{j}", eid, amt(rng) * rng.choice((1, -1)), account=rng.choice(("1630", "1630", "1630", "1930"))))
    cases.append([tables(entries, lines, "pre"), TODAY])
  return cases


def main() -> None:
  rng = random.Random(20261119)
  OUT.mkdir(parents=True, exist_ok=True)
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "skattekonto_ledger.json"
    cases = hand_cases() + random_cases(rng)
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}, ensure_ascii=False))
    subprocess.run(
      [
        "node",
        str(RUN),
        "parity:reconciliation_oracle.ts",
        "skattekontoLedger",
        str(inputs),
        "--out",
        str(OUT / "skattekonto_ledger.expected.json.gz"),
        # The connection state's ombud read reaches a server-only module.
        "--conditions",
        "react-server",
      ],
      check=True,
      env=dict(os.environ),
    )


if __name__ == "__main__":
  main()
