"""Record the reconciliation parity fixtures from Accounted (reconciliation.api.01, PLAN §6.2).

  docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_reconciliation.py

Fixtures, under services/api/src/api/tests/parity/reconciliation/:
- try_reconcile_transaction.expected.json.gz: src/lib/reconciliation/bank-reconciliation.ts#tryReconcileTransaction,
  against api.reconciliation.bank_reconciliation.try_reconcile_transaction.
- residual_dry_run.expected.json.gz: reconciliation_oracle.ts#residualDryRun (bookResidualAndLink with dryRun),
  against api.reconciliation.residual.residual_preview.

The matcher cases are hand-built around every rule (each of the four passes, the direction gate with zero sides, the
currency gate on the transaction and on foreign lines with and without amount_in_currency, the 0.005 / 0.01 amount
tolerances at magnitudes from 0.01 to 10^7, the 3- and 90-day windows across month, year and leap-day boundaries,
references of 3 and 4 UTF-16 units, bare numbers grouped every way, references with letters, mixed case and astral characters, best-of and first-wins over pools), then seeded
random pools. The residual cases cover each kind in both directions, the ZERO / TOO_LARGE / DIRECTION refusals at the
0.005 and 5000 boundaries, several rows and ledger lines, 3-decimal amounts, string amounts, and the date and
description fallbacks. Every residual case passes the reads (account, rows, entry), so what is recorded is the
arithmetic and the preview.

Deterministic: a re-record against the same Accounted commit reproduces both files byte for byte.
"""

import json
import os
import random
import subprocess
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
RUN = HERE / "run.mjs"
# bank-reconciliation.ts reaches server-only modules at the pin.
CONDITIONS = ("--conditions", "react-server")
OUT = ROOT / "services/api/src/api/tests/parity/reconciliation"


def run(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}, ensure_ascii=False))
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out), *CONDITIONS], check=True, env=dict(os.environ))


def shift(day: str, days: int) -> str:
  return (date.fromisoformat(day) + timedelta(days=days)).isoformat()


# ── tryReconcileTransaction ─────────────────────────────────────────────────────────────────────────────────────────


def tx(amount: Any, on: str = "2026-03-15", reference: str | None = None, currency: str = "SEK", tid: str = "tx-1") -> dict[str, Any]:
  return {"id": tid, "currency": currency, "amount": amount, "date": on, "reference": reference, "description": "Bankrad"}


def line(
  signed: Any,
  on: str = "2026-03-15",
  lid: str = "line-1",
  line_description: str | None = None,
  entry_description: str | None = "Verifikat",
  currency: str | None = None,
  amount_in_currency: Any = None,
) -> dict[str, Any]:
  """A candidate line moving `signed` on the bank account (+ debit, - credit); a string stays a string."""
  if isinstance(signed, str):
    debit, credit = (signed, 0) if not signed.startswith("-") else (0, signed[1:])
  else:
    debit, credit = (signed, 0) if signed >= 0 else (0, round(-signed, 6))
  row: dict[str, Any] = {
    "line_id": lid,
    "journal_entry_id": f"je-{lid}",
    "debit_amount": debit,
    "credit_amount": credit,
    "line_description": line_description,
    "entry_date": on,
    "voucher_number": 1,
    "voucher_series": "A",
    "entry_description": entry_description,
    "source_type": "manual",
  }
  if currency is not None:
    row["currency"] = currency
    row["amount_in_currency"] = amount_in_currency
  return row


def matcher_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  add = cases.append
  day = "2026-03-15"

  # Each pass, and the miss.
  add([tx(1250), [line(1250)]])
  add([tx(-1250, reference="OCR778899"), [line(-1250, shift(day, -40), entry_description="Faktura OCR778899")]])
  add([tx(-1250), [line(-1250, shift(day, 2))]])
  add([tx(50.01), [line(50)]])
  add([tx(1250), [line(1251)]])
  add([tx(1250), []])

  # The direction gate: income needs a debit, an expense a credit; zero amounts and empty sides match nothing.
  for amount, signed in [(100, -100), (-100, 100), (0, 100), (0, -100), (100, 0), (-100, 0), (0, 0)]:
    add([tx(amount), [line(signed)]])
  add([tx(100), [{**line(100), "credit_amount": 100}]])
  add([tx(-100), [{**line(-100), "debit_amount": 100}]])
  add([tx(100), [{**line(100), "debit_amount": None}]])

  # The currency gate.
  add([tx(100, currency="EUR"), [line(100)]])
  add([tx(100, currency="EUR"), [line(100)], "EUR"])
  add([tx(100, currency="EUR"), [line(1150, currency="EUR", amount_in_currency=100)], "EUR"])
  add([tx(-100, currency="EUR"), [line(-1150, currency="EUR", amount_in_currency="100.00")], "EUR"])
  add([tx(-100, currency="EUR"), [line(-1150, currency="EUR", amount_in_currency=-100)], "EUR"])
  add([tx(100, currency="EUR"), [line(1150, currency="EUR", amount_in_currency=None)], "EUR"])
  add([tx(100, currency="EUR"), [line(1150, currency="USD", amount_in_currency=100)], "EUR"])
  add([tx(100, currency="EUR"), [line(100)], "EUR"])
  add([tx(100, currency="SEK"), [line(100, currency="EUR", amount_in_currency=9)], "SEK"])
  add([tx(100, currency="EUR"), [line(1150, currency="EUR", amount_in_currency="abc")], "EUR"])
  add([tx(100.004, currency="EUR"), [line(1150, currency="EUR", amount_in_currency=100)], "EUR"])
  add([tx(100), [line(100)], "EUR"])

  # The amount tolerances at several magnitudes, at the exact date (passes 1 and 4) and two days off (pass 3).
  magnitudes = [0.01, 0.5, 1, 9.99, 10, 50, 99.99, 100, 1234.56, 12345.67, 99999.99, 1000000, 9999999.99]
  deltas = [0, 0.001, 0.004, 0.0049, 0.0049999, 0.005, 0.0050001, 0.0051, 0.006, 0.009, 0.0099, 0.01, 0.0100001, 0.0101, 0.011, 0.02]
  for m in magnitudes:
    for d in deltas:
      for sign in (1, -1):
        for flip in (False, True):
          a, b = (m + d, m) if not flip else (m, m + d)
          a_amt = round(sign * a, 7)
          b_amt = round(sign * b, 7)
          add([tx(a_amt), [line(b_amt)]])
          if d in (0.004, 0.005, 0.0099, 0.01, 0.0101):
            add([tx(a_amt), [line(b_amt, shift(day, 2))]])
  # Pairs whose double difference straddles the band although their decimal difference sits on it.
  for whole in [1, 2, 3, 7, 10, 33, 64, 100, 128, 255, 256, 511, 512, 1000, 1023, 1024, 4096, 65535, 65536, 1048576]:
    for cents in (0.005, 0.01, -0.005, -0.01):
      add([tx(round(whole + cents, 6)), [line(whole)]])
      add([tx(-whole), [line(round(-(whole + cents), 6))]])

  # Pairs whose double difference is exactly 0.005 or 0.01 (the strict and the inclusive bound).
  for a, b in [(0.01, 0.005), (0.02, 0.01), (0.03, 0.02), (0.015, 0.01), (0.25, 0.245), (0.5, 0.49), (0.5, 0.495), (0.75, 0.74), (0.75, 0.745)]:
    for sign in (1, -1):
      add([tx(sign * a), [line(sign * b)]])
      add([tx(sign * b), [line(sign * a)]])
      add([tx(sign * a), [line(sign * b, shift(day, 3))]])

  # The windows: 3 days (pass 3) and 90 days (pass 2), across month, year and leap-day boundaries.
  for base in ["2026-03-15", "2026-01-01", "2025-12-30", "2024-02-28", "2024-03-01", "2026-12-31"]:
    for off in [-5, -4, -3, -2, -1, 0, 1, 2, 3, 4, 5]:
      add([tx(-420, base), [line(-420, shift(base, off))]])
    for off in [-91, -90, -89, -4, 4, 89, 90, 91, 120]:
      add([tx(-420, base, reference="12345678"), [line(-420, shift(base, off), entry_description="Betalning 12345678")]])
  # Date-time strings on one side (new Date of an ISO date-time) and a malformed date.
  add([tx(-420, "2026-03-15T23:00:00Z"), [line(-420, "2026-03-18")]])
  add([tx(-420, "2026-03-15"), [line(-420, "2026-03-18T00:00:01Z")]])
  add([tx(-420, "2026-03-15"), [line(-420, "not-a-date")]])

  # References: length (UTF-16 units), case, where it appears.
  refs = [None, "", "abc", "abcd", "ABCD", "AbCd1234", "😀a", "😀ab", "ÅÄÖ1", "åäö", "1234", " 12 "]
  for ref in refs:
    for where in ("line", "entry", "neither", "null"):
      desc = f"Avser {('abcd' if ref is None else ref).lower()} mars"
      ld = desc if where == "line" else None
      ed = desc if where == "entry" else ("Annat" if where == "neither" else None)
      add([tx(-99.5, day, reference=ref), [line(-99.5, shift(day, 30), line_description=ld, entry_description=ed)]])
  add([tx(-99.5, day, reference="OCR1"), [line(-99.5, shift(day, 30), entry_description="ocr1 och mer")]])
  add([tx(-99.5, day, reference="ocr1"), [line(-99.5, shift(day, 30), entry_description="OCR1")]])
  # A bare number needs four digits and matches however the bank grouped them; one with letters only as written.
  references = (
    "1234 5678",
    "12-34/56.78",
    "12345678",
    "123",
    "1 2 3",
    "1.234",
    "12-34",
    "F-101",
    "INV-42",
    "Hyra feb 2026",
    "2026",
    " 2026 ",
    "A1",
    "Abcd",
    "ab1 ",
  )
  texts = (
    "Faktura 12345678",
    "Faktura 1234 5678 betald",
    "912345678",
    "Hyra mars 2026",
    "Hyra feb 2026",
    "inv-42 och f-101",
    "INV-421",
    "Ref 1234",
    "Abcd A1 ab1",
    "12-34",
  )
  for ref in references:
    for text in texts:
      add([tx(-99.5, day, reference=ref), [line(-99.5, shift(day, 30), entry_description=text)]])
      add([tx(-99.5, day, reference=ref), [line(-99.5, shift(day, 30), line_description=text)]])
  # A reference with the amount off by the fuzzy band only: no reference pass without an exact amount.
  add([tx(-99.51, day, reference="OCR12345"), [line(-99.5, shift(day, 30), entry_description="OCR12345")]])

  # Pools: the best pass wins, the first of equals is kept, unrankable lines are skipped.
  add([tx(500), [line(500.01, lid="a"), line(500, shift(day, 1), lid="b"), line(500, lid="c"), line(500, lid="d")]])
  add([tx(500), [line(500, shift(day, 1), lid="a"), line(500, shift(day, -1), lid="b")]])
  add([tx(500), [line(-500, lid="a"), line(500.01, lid="b")]])
  add([tx(500, reference="REF9999"), [line(500, shift(day, 2), lid="a"), line(500, shift(day, 60), lid="b", entry_description="REF9999")]])
  add([tx(500, currency="EUR"), [line(5000, lid="a"), line(5600, lid="b", currency="EUR", amount_in_currency=500)], "EUR"])
  # String amounts as a PostgREST row may carry them.
  add([tx(-1250.5), [line("-1250.50")]])
  add([tx(1250.5), [line("1250.50")]])
  add([tx("1250.50"), [line(1250.5)]])

  # Seeded pools.
  for _ in range(1500):
    sign = rng.choice((1, -1))
    amount = round(sign * rng.uniform(0.01, 50000), rng.choice((0, 1, 2, 2, 2, 3)))
    base = (date(2024, 1, 1) + timedelta(days=rng.randint(0, 900))).isoformat()
    ref = rng.choice([None, None, "", "OCR" + str(rng.randint(10, 99999)), str(rng.randint(100, 99999999))])
    currency = rng.choice(["SEK"] * 6 + ["EUR"])
    expected = rng.choice(["SEK"] * 3 + [currency])
    pool = []
    for i in range(rng.randint(1, 5)):
      d = rng.choice([0, 0, 0, 0.001, 0.004, 0.005, 0.006, 0.01, 0.011, 1, 50])
      d *= rng.choice((1, -1))
      line_amount = round(amount + d, 6) if rng.random() < 0.9 else round(-amount, 6)
      on = shift(base, rng.choice([0, 0, 1, -2, 3, 4, -4, 30, 90, 91, -100]))
      desc = rng.choice([None, "Betalning", f"Betalning {ref}" if ref else "Betalning", "Leverantör"])
      fx = rng.random() < 0.3
      pool.append(
        line(
          line_amount,
          on,
          lid=f"l{i}",
          line_description=rng.choice([None, desc]),
          entry_description=desc,
          currency="EUR" if fx else None,
          amount_in_currency=(round(abs(line_amount) / 11, 2) if rng.random() < 0.5 else abs(amount)) if fx else None,
        )
      )
    args: list[object] = [tx(amount, base, reference=ref, currency=currency), pool]
    if expected != "SEK" or rng.random() < 0.3:
      args.append(expected)
    add(args)
  return cases


# ── bookResidualAndLink dry run ─────────────────────────────────────────────────────────────────────────────────────

COMPANY = "company-1"
CASH_ID = "6f9619ff-8b86-4011-b42d-00c04fc964ff"
ENTRY_ID = "2f1c0a8e-5d3b-4c7a-9e1f-0a1b2c3d4e5f"
KINDS = ["bank_fee", "rounding", "interest_income", "interest_expense"]


def tx_id(i: int) -> str:
  return f"00000000-0000-4000-8000-{i:012d}"


def residual_case(
  tx_amounts: list[Any],
  entry_lines: list[tuple[str, Any, Any]],
  kind: str,
  *,
  ledger: str = "1930",
  currency: str | None = "SEK",
  dates: list[str] | None = None,
  entry_date: Any = "absent",
  description: Any = "absent",
  entry_description: str | None = "Leverantörsfaktura 4711",
  tx_descriptions: list[str | None] | None = None,
) -> list[object]:
  ids = [tx_id(i + 1) for i in range(len(tx_amounts))]
  on = dates or [shift("2026-06-01", i) for i in range(len(tx_amounts))]
  descs = tx_descriptions or ["Bankrad"] * len(tx_amounts)
  tables = {
    "cash_accounts": [{"id": CASH_ID, "company_id": COMPANY, "ledger_account": ledger, "currency": currency}],
    "transactions": [
      {
        "id": i,
        "company_id": COMPANY,
        "date": d,
        "amount": a,
        "description": desc,
        "journal_entry_id": None,
        "is_ignored": False,
        "cash_account_id": CASH_ID,
      }
      for i, a, d, desc in zip(ids, tx_amounts, on, descs, strict=True)
    ],
    "journal_entries": [
      {
        "id": ENTRY_ID,
        "company_id": COMPANY,
        "status": "posted",
        "description": entry_description,
        "lines": [{"account_number": acc, "debit_amount": dr, "credit_amount": cr} for acc, dr, cr in entry_lines],
      }
    ],
  }
  body: dict[str, Any] = {"external_ids": ids, "journal_entry_id": ENTRY_ID, "kind": kind}
  if entry_date != "absent":
    body["entry_date"] = entry_date
  if description != "absent":
    body["description"] = description
  return [tables, COMPANY, f"bank:{CASH_ID}", body]


def out_entry(amount: Any, ledger: str = "1930") -> list[tuple[str, Any, Any]]:
  return [("5010", amount, 0), (ledger, 0, amount)]


def in_entry(amount: Any, ledger: str = "1930") -> list[tuple[str, Any, Any]]:
  return [(ledger, amount, 0), ("3001", 0, amount)]


def residual_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  add = cases.append
  for kind in KINDS:
    # Out: the bank paid more than booked (a fee or an interest cost); in: it received more.
    add(residual_case([-510], out_entry(500), kind))
    add(residual_case([1012.5], in_entry(1000), kind))
    add(residual_case([-499.99], out_entry(500), kind))
    add(residual_case([1000], in_entry(1000.01), kind))
    # The ZERO band and the 5000 cap.
    for gap in [0, 0.001, 0.004, 0.0049, 0.005, 0.0051, 0.006, 0.01, -0.004, -0.005, -0.006, -0.01]:
      add(residual_case([round(-500 - gap, 6)], out_entry(500), kind))
      add(residual_case([round(1000 + gap, 6)], in_entry(1000), kind))
    for gap in [4999.99, 4999.994, 4999.995, 5000, 5000.004, 5000.005, 5000.01, 5001, 125000]:
      add(residual_case([round(-500 - gap, 6)], out_entry(500), kind))
      add(residual_case([round(1000 + gap, 6)], in_entry(1000), kind))

  # Several rows, several lines on the bank account, other accounts ignored, string amounts, 3-decimal amounts.
  add(residual_case([-200, -150.25, -149.8], out_entry(500), "bank_fee"))
  add(residual_case([-0.1, -0.2], [("5010", 0.25, 0), ("1930", 0, 0.1), ("1930", 0, 0.15)], "rounding"))
  add(residual_case([-100.005], out_entry(100), "rounding"))
  add(residual_case([-100.015], out_entry(100), "rounding"))
  add(residual_case([100.005, 0.001], in_entry(100), "rounding"))
  add(residual_case([1.005], in_entry(1), "interest_income"))
  add(residual_case([-1.005], out_entry(1), "interest_expense"))
  add(residual_case(["-510.00"], [("5010", "500.00", "0"), ("1930", "0", "500.00")], "bank_fee"))
  add(residual_case(["-510.00", None], [("5010", "500.00", None), ("1930", None, "500.00")], "bank_fee"))
  add(residual_case([-510], [("1931", 0, 500), ("5010", 500, 0)], "bank_fee"))
  add(residual_case([-40], [("1931", 0, 500), ("1930", 0, 30), ("5010", 530, 0)], "bank_fee"))
  add(residual_case([-510], out_entry(500, "1932"), "bank_fee", ledger="1932", currency="EUR"))
  add(residual_case([-510], out_entry(500), "bank_fee", currency=None))
  add(residual_case([-510], [], "bank_fee"))
  add(residual_case([0.1, 0.2], in_entry(0.29), "rounding"))
  add(residual_case([0.1, 0.2], in_entry(0.3), "rounding"))

  # Dates: the latest row's date, a given date, an empty one (?? keeps it).
  add(residual_case([-100, -200, -15], out_entry(300), "bank_fee", dates=["2026-06-03", "2026-06-10", "2026-05-30"]))
  add(residual_case([-315], out_entry(300), "bank_fee", entry_date="2026-06-30"))
  add(residual_case([-315], out_entry(300), "bank_fee", entry_date=""))
  add(residual_case([-315], out_entry(300), "bank_fee", entry_date=None))
  # Descriptions: given, padded, blank, and the fallbacks to the entry, the first row and 'avstämning'.
  add(residual_case([-315], out_entry(300), "bank_fee", description="  Avgift för utlandsbetalning  "))
  add(residual_case([-315], out_entry(300), "bank_fee", description="   "))
  add(residual_case([-315], out_entry(300), "bank_fee", description=None))
  add(residual_case([-315], out_entry(300), "bank_fee", entry_description="  "))
  add(residual_case([-315], out_entry(300), "bank_fee", entry_description=None, tx_descriptions=["  Swish  "]))
  add(residual_case([-315], out_entry(300), "bank_fee", entry_description=None, tx_descriptions=[None]))
  add(residual_case([-315], out_entry(300), "interest_expense", entry_description="", tx_descriptions=[""]))

  # Seeded selections.
  for _ in range(600):
    n = rng.randint(1, 6)
    total = round(rng.uniform(1, 80000), 2) * rng.choice((1, -1))
    parts = [round(total / n + rng.uniform(-50, 50), rng.choice((2, 2, 2, 3))) for _ in range(n - 1)]
    parts.append(round(total - sum(parts), 2))
    gap = rng.choice([0, 0.001, 0.004, 0.005, 0.01, 0.05, 1, 2.5, 9.99, 25, 4999.99, 5000, 5000.01, 6000]) * rng.choice((1, -1))
    booked = round(abs(total - gap), 2)
    lines = out_entry(booked) if total < 0 else in_entry(booked)
    if rng.random() < 0.3:
      split = round(booked * rng.random(), 2)
      lines = [
        ("5010" if total < 0 else "1930", booked if total < 0 else split, 0),
        ("1930", 0, split) if total < 0 else ("1930", round(booked - split, 2), 0),
        ("1930", 0, round(booked - split, 2)) if total < 0 else ("3001", 0, booked),
      ]
    if rng.random() < 0.2:
      lines = [(a, str(dr), str(cr)) for a, dr, cr in lines]
    add(residual_case(parts, lines, rng.choice(KINDS), dates=[shift("2026-02-01", rng.randint(0, 60)) for _ in range(n)]))
  return cases


def main() -> None:
  rng = random.Random(20261117)
  OUT.mkdir(parents=True, exist_ok=True)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    run(
      "src/lib/reconciliation/bank-reconciliation.ts",
      "tryReconcileTransaction",
      matcher_cases(rng),
      OUT / "try_reconcile_transaction.expected.json.gz",
      t,
    )
    run("parity:reconciliation_oracle.ts", "residualDryRun", residual_cases(rng), OUT / "residual_dry_run.expected.json.gz", t)


if __name__ == "__main__":
  main()
