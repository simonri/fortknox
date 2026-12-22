"""Record the reconciliation.api.02 parity fixture from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_reconciliation_api02.py

Fixtures, under services/api/src/api/tests/parity/reconciliation/:
- find_exact_covering_set.expected.json.gz: src/lib/reconciliation/covering-set.ts#findExactCoveringSet, against
  api.reconciliation.covering_set.find_exact_covering_set.
- linked_voucher_pick.expected.json.gz: reconciliation_oracle.ts#linkedVoucherPick (the bank row
  autoReconcileTransactionForLinkedVoucher picks, over in-memory tables), against
  api.reconciliation.bank_reconciliation.pick_voucher_link_transaction. Cases sit on the 0.005 bound the TS compares
  in doubles: 3-decimal movements and amounts (100.01 against 100.005, where the double gap is 0.00500000000000966),
  movements at the tolerance, both directions, foreign amount_in_currency legs, zero and wrong-side candidates, two
  candidates in the band, then seeded random pools around the bound.
- reconciliation_status / link_split / gl_balance / opening_balance_floor.expected.json.gz:
  reconciliation_oracle.ts#reconciliationStatus, #linkSplitDryRun, #glAccountBalance and #glOpeningBalanceFloor (the
  real getReconciliationStatus over the facts bank_facts() answers from the case's rows, linkTransactionToVouchers with
  dryRun, with and without rows holding the verifikat, sumAccountBalance and findOpeningBalanceFloor over in-memory
  tables), against api.reconciliation.bank_reconciliation.get_reconciliation_status, resolve_voucher_allocations and api.reconciliation.gl_balance.net_debit_minus_credit /
  opening_balance_floor_of. Grid and 3-decimal amounts summed over several rows and lines, so the doubles' sums and
  roundings are what is compared; a separate seed, so the two fixtures above re-record byte for byte.

Hand-built cases around every rule (the öre conversion of doubles such as 400.01, 999.99, 0.1 + 0.2 and half-öre
amounts, non-positive targets and candidates, candidates above the target, the size cap and the pool cap, the
smallest-set-first and closest-date tie-breaks, equal-distance sets where the first found wins, and the sort on
distance, amount and id), then seeded random pools that contain a planted set of one to five vouchers.

Deterministic: a re-record against the same Accounted commit reproduces the file byte for byte.
"""

import json
import os
import random
import subprocess
import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
RUN = HERE / "run.mjs"
# bank-reconciliation.ts reaches server-only modules at the pin.
CONDITIONS = ("--conditions", "react-server")
OUT = ROOT / "services/api/src/api/tests/parity/reconciliation"


def c(cid: str, amount: Any, days: Any = 0, **extra: Any) -> dict[str, Any]:
  return {"id": cid, "amount": amount, "dateDistanceDays": days, **extra}


def hand_cases() -> list[list[object]]:
  cases: list[list[object]] = [
    [100, []],
    [0, [c("a", 100)]],
    [-100, [c("a", 100)]],
    [0.004, [c("a", 0.004)]],
    [0.005, [c("a", 0.005)]],
    [0.01, [c("a", 0.01)]],
    [1000, [c("a", 999), c("b", 1000), c("c", 1)]],
    [88250, [c("A57", 62500), c("A58", 25750), c("A56", 150)]],
    [1000, [c("pair-1", 400, 0), c("pair-2", 600, 0), c("single", 1000, 3)]],
    [1000, [c("far", 1000, 6), c("near", 1000, 1)]],
    [1000, [c("a", 999.99)]],
    [1000.01, [c("a", 600), c("b", 400.01)]],
    [1000, [c("a", 600), c("b", 400.01)]],
    [0.3, [c("a", 0.1), c("b", 0.2)]],
    [0.3, [c("a", 0.1), c("b", 0.2), c("c", 0.3, 5)]],
    [1.005, [c("a", 1.005)]],
    [1.015, [c("a", 1.005), c("b", 0.01)]],
    [10.235, [c("a", 10.235)]],
    [500, [c("big", 5000), c("zero", 0), c("neg", -500), c("ok", 500)]],
    [1000, [c("a", 100), c("b", 200), c("c", 300), c("d", 400)], {"maxSize": 3}],
    [1000, [c("a", 100), c("b", 200), c("c", 300), c("d", 400)], {"maxSize": 4}],
    [1000, [c("a", 100), c("b", 200), c("c", 300), c("d", 400)], {"maxSize": 0}],
    [1000, [c("near-1", 100, 0), c("near-2", 200, 0), c("far-1", 700, 5)], {"maxCandidates": 2}],
    [1000, [c("near-1", 100, 0), c("near-2", 200, 0), c("far-1", 700, 5)], {"maxCandidates": 3}],
    [100, [c("a", 100)], {"maxCandidates": 0}],
    [100, [c("a", 100)], {"maxCandidates": -3, "maxSize": -1}],
    # Equal distance: the first set the walk finds stays (strict <).
    [300, [c("x", 100, 1), c("y", 200, 1), c("z", 150, 1), c("w", 150, 1)]],
    [300, [c("x", 100, 2), c("y", 200, 0), c("z", 150, 1), c("w", 150, 1)]],
    # Sort ties: same distance and amount, ordered by id.
    [100, [c("b", 100, 2), c("a", 100, 2), c("c", 100, 1)]],
    [100, [c("b", 100, 2), c("a", 100, 2)]],
    [300, [c("m", 100, 0), c("n", 200, 0), c("o", 300, 9)]],
    # Extra keys come back as passed.
    [250, [c("e1", 100, 1, voucher="A1", entry_date="2026-07-31"), c("e2", 150, 2, voucher="A2")]],
    [62500.5, [c("a", 62500.5)]],
    [12345.67, [c("a", 12345.66), c("b", 0.01), c("c", 12345.67, 30)]],
  ]
  return cases


def random_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  for i in range(400):
    n = rng.randint(1, 60)
    pool = [c(f"v{i}-{k}", round(rng.uniform(1, 50000), rng.choice((0, 2, 2, 2, 3))), rng.randint(0, 10)) for k in range(n)]
    planted = rng.sample(pool, k=min(len(pool), rng.randint(1, 5)))
    target: Any = round(sum(p["amount"] for p in planted), 2)
    if rng.random() < 0.15:
      target = round(target + rng.choice((0.01, -0.01, 0.004, 0.005)), 3)
    opts: dict[str, Any] = {}
    if rng.random() < 0.2:
      opts["maxSize"] = rng.randint(1, 5)
    if rng.random() < 0.2:
      opts["maxCandidates"] = rng.randint(1, 60)
    cases.append([target, pool, opts] if opts else [target, pool])
  # A busy account, as the TS test builds it.
  many = [c(f"v{k}", 100 + (k % 37) * 13, k % 8) for k in range(200)]
  cases.append([100 + 113 + 126 + 139, many])
  return cases


def sek(movement: Any) -> dict[str, Any]:
  """A SEK cash line moving `movement` (+ in = debit, - out = credit)."""
  if movement >= 0:
    return {"debit_amount": movement, "credit_amount": 0, "currency": "SEK", "amount_in_currency": None}
  return {"debit_amount": 0, "credit_amount": -movement, "currency": "SEK", "amount_in_currency": None}


def fx(movement: Any, currency: str = "EUR", sek_amount: Any = 1150) -> dict[str, Any]:
  """A foreign cash line: the SEK side gives the direction, amount_in_currency the magnitude."""
  side = {"debit_amount": sek_amount, "credit_amount": 0} if movement >= 0 else {"debit_amount": 0, "credit_amount": sek_amount}
  return {**side, "currency": currency, "amount_in_currency": abs(movement)}


def t(tid: str, amount: Any) -> dict[str, Any]:
  return {"id": tid, "amount": amount}


def pick_hand_cases() -> list[list[object]]:
  return [
    [sek(100.005), "SEK", [t("a", 100.01)]],
    [sek(100.005), "SEK", [t("a", "100.01")]],
    [sek(100.005), "SEK", [t("a", 100.0)]],
    [sek(100.005), "SEK", [t("a", 100)]],
    [sek(-100.005), "SEK", [t("a", -100.01)]],
    [sek(-100.005), "SEK", [t("a", -100)]],
    [sek(100.01), "SEK", [t("a", 100.005)]],
    [sek(100.01), "SEK", [t("a", 100.015)]],
    [sek(100.01), "SEK", [t("a", 100.004)]],
    [sek(100.01), "SEK", [t("a", 100.006)]],
    [sek(100.01), "SEK", [t("a", 100.01)]],
    [sek(0.015), "SEK", [t("a", 0.01)]],
    [sek(0.015), "SEK", [t("a", 0.02)]],
    [sek(1.005), "SEK", [t("a", 1.0)]],
    [sek(1.005), "SEK", [t("a", 1.01)]],
    [sek(10.235), "SEK", [t("a", 10.24)]],
    [sek(10.235), "SEK", [t("a", 10.23)]],
    [sek(12345.675), "SEK", [t("a", 12345.68)]],
    [sek(12345.675), "SEK", [t("a", 12345.67)]],
    [sek(1000000.005), "SEK", [t("a", 1000000.01)]],
    [sek(1000000.005), "SEK", [t("a", 1000000)]],
    [sek(0.005), "SEK", [t("a", 0.005)]],
    [sek(0.004), "SEK", [t("a", 0.004)]],
    [sek(-0.005), "SEK", [t("a", -0.005)]],
    [sek(0.006), "SEK", [t("a", 0.006)]],
    [sek(0.006), "SEK", [t("a", 0.001)]],
    [sek(0.006), "SEK", [t("a", 0.011)]],
    [sek(0), "SEK", [t("a", 0)]],
    [sek(100), "SEK", [t("a", -100)]],
    [sek(100), "SEK", [t("a", 0)]],
    [sek(100), "SEK", [t("a", 100), t("b", 100.004)]],
    [sek(100.005), "SEK", [t("a", 100.01), t("b", 100.0)]],
    [sek(100.005), "SEK", [t("a", 100.01), t("b", 100.009)]],
    [sek(100), "SEK", [t("a", None)]],
    [sek(100), "SEK", []],
    [{"debit_amount": "100.005", "credit_amount": "0", "currency": "SEK", "amount_in_currency": None}, "SEK", [t("a", "100.01")]],
    [{"debit_amount": 200.005, "credit_amount": 100, "currency": "SEK", "amount_in_currency": None}, "SEK", [t("a", 100.01)]],
    [{"debit_amount": 200.015, "credit_amount": 100.01, "currency": "SEK", "amount_in_currency": None}, "SEK", [t("a", 100.01)]],
    [fx(100.005), "EUR", [t("a", 100.01)]],
    [fx(100.005), "EUR", [t("a", 100.0)]],
    [fx(-100.005), "EUR", [t("a", -100.01)]],
    [fx(100.01), "EUR", [t("a", 100.005)]],
    [fx(0.005), "EUR", [t("a", 0.005)]],
    [{"debit_amount": 1150, "credit_amount": 0, "currency": "EUR", "amount_in_currency": None}, "EUR", [t("a", 100)]],
    [{"debit_amount": 1150, "credit_amount": 0, "currency": "USD", "amount_in_currency": 100}, "EUR", [t("a", 100)]],
    [{"debit_amount": 0, "credit_amount": 0, "currency": "EUR", "amount_in_currency": 100}, "EUR", [t("a", 100)]],
  ]


def pick_random_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  for i in range(600):
    base = round(rng.uniform(0.01, 10 ** rng.randint(1, 7)), 2)
    movement = round(base + rng.choice((0, 0.005, -0.005, 0.004, -0.004, 0.006)), 3)
    if rng.random() < 0.3:
      movement = -movement
    pool = []
    for k in range(rng.randint(0, 4)):
      delta = rng.choice((0, 0.005, -0.005, 0.01, -0.01, 0.004, 0.006, 0.0049, 0.0051, 1))
      amount: Any = round(abs(movement) + delta, rng.choice((2, 3, 4)))
      if movement < 0 and rng.random() < 0.9:
        amount = -amount
      if rng.random() < 0.1:
        amount = str(amount)
      pool.append(t(f"r{i}-{k}", amount))
    line = fx(movement) if rng.random() < 0.25 else sek(movement)
    cases.append([line, line["currency"], pool])
  return cases


COMPANY = "company-1"


def amt(rng: random.Random, top: float = 5000) -> float:
  """A grid or 3-decimal amount (journal_entry_lines and transactions.amount are unbounded numeric)."""
  return round(rng.uniform(0.001, top), rng.choice((2, 3, 3)))


def entry(eid: str, entry_date: str, status: str = "posted", source_type: str = "manual", number: int | None = 1) -> dict[str, Any]:
  return {
    "id": eid,
    "company_id": COMPANY,
    "entry_date": entry_date,
    "status": status,
    "source_type": source_type,
    "voucher_series": "A",
    "voucher_number": number,
  }


def line(lid: str, eid: str, movement: Any, account: str = "1930", currency: str = "SEK", foreign: Any = None) -> dict[str, Any]:
  """A line moving `movement` on the account (+ debit, - credit); amount_in_currency `foreign` for a foreign document."""
  if movement is None or isinstance(movement, str):
    debit, credit = movement, 0  # a raw column value, passed through
  else:
    debit, credit = (movement, 0) if movement >= 0 else (0, -movement)
  return {
    "id": lid,
    "journal_entry_id": eid,
    "account_number": account,
    "debit_amount": debit,
    "credit_amount": credit,
    "currency": currency,
    "amount_in_currency": foreign,
  }


def tx(tid: str, amount: Any, tx_date: str = "2026-03-10", currency: str = "SEK", journal_entry_id: str | None = None, ignored: bool = False) -> dict[str, Any]:
  return {
    "id": tid,
    "company_id": COMPANY,
    "date": tx_date,
    "amount": amount,
    "currency": currency,
    "journal_entry_id": journal_entry_id,
    "reconciliation_method": "manual" if journal_entry_id else None,
    "is_ignored": ignored,
    "cash_account_id": None,
  }


def rpc_row(ln: dict[str, Any], ent: dict[str, Any]) -> dict[str, Any]:
  """A get_account_gl_lines_for_matching row for a line (the RPC projects neither currency nor amount_in_currency)."""
  return {
    "line_id": ln["id"],
    "journal_entry_id": ent["id"],
    "entry_date": ent["entry_date"],
    "voucher_number": ent["voucher_number"],
    "voucher_series": "A",
    "debit_amount": ln["debit_amount"],
    "credit_amount": ln["credit_amount"],
    "linked_transaction_count": 0,
  }


def status_tables(
  txs: list[dict[str, Any]],
  entries: list[dict[str, Any]],
  lines: list[dict[str, Any]],
  links: list[dict[str, Any]] | None = None,
  unmatched: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
  by_id = {e["id"]: e for e in entries}
  rpc = [rpc_row(ln, by_id[ln["journal_entry_id"]]) for ln in lines if ln["id"] in set(unmatched or [])] if unmatched is not None else []
  rpc.sort(key=lambda r: (r["entry_date"], r["voucher_number"], r["line_id"]))
  return {
    "transactions": sorted(txs, key=lambda t: t["id"]),
    "transaction_voucher_links": links or [],
    "journal_entries": entries,
    "journal_entry_lines": sorted(lines, key=lambda ln: ln["id"]),
    "rpc:get_account_gl_lines_for_matching": rpc,
  }


CASH_ACCOUNT = "11111111-1111-4111-8111-111111111111"


def bank_facts(tables: dict[str, Any], currency: str) -> dict[str, Any]:
  """What get_bank_reconciliation_facts answers for the case's rows without a window, its sums exact as SQL's numeric
  are. (The port's own read is checked against real Postgres rows, not here.)"""

  def dec(value: Any) -> Decimal:
    return Decimal(str(value or 0))

  def amount(ln: dict[str, Any]) -> Decimal | None:
    movement = dec(ln["debit_amount"]) - dec(ln["credit_amount"])
    if currency == "SEK":
      return movement
    if ln["currency"] != currency or ln["amount_in_currency"] is None:
      return None
    return abs(dec(ln["amount_in_currency"])) * (1 if movement > 0 else -1 if movement < 0 else 0)

  entries = {e["id"]: e for e in tables["journal_entries"] if e["status"] in ("posted", "reversed")}
  lines = [ln for ln in tables["journal_entry_lines"] if ln["account_number"] == "1930" and ln["journal_entry_id"] in entries]

  def is_ib(ln: dict[str, Any]) -> bool:
    e = entries[ln["journal_entry_id"]]
    return e["source_type"] == "opening_balance" and e["status"] == "posted"

  floor = max((entries[ln["journal_entry_id"]]["entry_date"] for ln in lines if is_ib(ln)), default=None)
  counted = [ln for ln in lines if floor is None or entries[ln["journal_entry_id"]]["entry_date"] >= floor]
  ib = [amount(ln) for ln in counted if is_ib(ln)]
  moved = [(ln, amount(ln)) for ln in counted if not is_ib(ln)]
  opening = None if any(a is None for a in ib) else sum((a or Decimal(0) for a in ib), Decimal(0))
  correction = [a or Decimal(0) for ln, a in moved if entries[ln["journal_entry_id"]]["source_type"] in ("storno", "correction")]

  held: dict[str, list[str]] = {}
  for link in tables["transaction_voucher_links"]:
    held.setdefault(link["transaction_id"], []).append(link["journal_entry_id"])
  on_account = {ln["journal_entry_id"] for ln in lines}
  rows = [t for t in tables["transactions"] if t["currency"] == currency]
  in_window = []
  for t in rows:
    anchors = [i for i in [t["journal_entry_id"], *held.get(t["id"], [])] if i]
    dates = [entries[i]["entry_date"] for i in anchors if i in on_account]
    if floor is None or (max(dates) if dates else t["date"]) >= floor:
      in_window.append((dec(t["amount"]), bool(anchors), t["is_ignored"]))
  live = [(a, linked) for a, linked, ignored in in_window if not ignored]
  ignored_amounts = [a for a, _, ignored in in_window if ignored]
  unmatched = [a for a, linked in live if not linked]

  def total(values: Any) -> float:
    return float(sum(values, Decimal(0)))

  candidates = tables["rpc:get_account_gl_lines_for_matching"]
  entry_amounts: dict[str, float | None] | None = None
  if currency != "SEK" and candidates:
    entry_amounts = {}
    for eid in {c["journal_entry_id"] for c in candidates}:
      amounts = [amount(ln) for ln in lines if ln["journal_entry_id"] == eid]
      entry_amounts[eid] = None if any(a is None for a in amounts) else total(amounts)
    entry_amounts = dict(sorted(entry_amounts.items()))
  return {
    "ib_floor": floor,
    "effective_from": floor,
    "gl": {
      "balance": total([a or Decimal(0) for _, a in moved] + [opening or Decimal(0)]),
      "opening_balance": None if opening is None else float(opening),
      "correction_adjustment": total(correction),
      "unconvertible_line_count": sum(1 for _, a in moved if a is None),
    },
    "bank": {
      "count": len(live),
      "total": total(a for a, _ in live),
      "inflow": total(max(a, Decimal(0)) for a, _ in live),
      "outflow": total(min(a, Decimal(0)) for a, _ in live),
      "ignored_count": len(ignored_amounts),
      "ignored_total": total(ignored_amounts),
      "matched_count": sum(1 for _, linked in live if linked),
      "unmatched_count": len(unmatched),
      "unmatched_total": total(unmatched),
      "history_start": min((t["date"] for t in rows), default=None),
    },
    "read_window_cash_accounts": 0,
    "saldo": None,
    "candidates": candidates,
    "entry_amounts": entry_amounts,
  }


def status_args(cases: list[list[Any]], rng: random.Random) -> list[list[object]]:
  """The oracle's arguments per case: the facts, and for some a scoped account with the saldo the bank reported (its rows
  summed through the day, a missing balance, a day before the history), some candidates partly allocated."""
  out: list[list[object]] = []
  for tables, currency in cases:
    facts = bank_facts(tables, currency)
    cash_account = None
    if rng.random() < 0.5:
      cash_account = CASH_ACCOUNT
      facts["read_window_cash_accounts"] = None
      day = rng.choice(("2026-03-15", "2026-03-31", "2025-12-01"))
      facts["saldo"] = {
        "balance": rng.choice((None, round(rng.uniform(-9000, 9000), 2), round(rng.uniform(-9000, 9000), 3), round(rng.uniform(0, 9000), 2))),
        "balance_updated_at": f"{day}T{rng.choice(('08:15:00', '21:30:00'))}+00:00",
        "balance_date": day,
        "rows_total": facts["bank"]["total"],
      }
    if rng.random() < 0.3:
      facts["candidates"] = [{**c, "remaining_amount": round(rng.uniform(-500, 500), 3) if rng.random() < 0.4 else None} for c in facts["candidates"]]
    out.append([facts, currency, cash_account])
  return out


def status_hand_cases() -> list[list[object]]:
  cases: list[list[object]] = []
  # The verifier's four-term sum: 39.495 exact, 39.50 in Node's doubles.
  four = [-34.049, 58.844, -44.369, 59.069]
  cases.append([status_tables([tx(f"t{i}", a) for i, a in enumerate(four)], [], []), "SEK"])
  e = [entry(f"e{i}", "2026-03-10", number=i + 1) for i in range(4)]
  cases.append([status_tables([], e, [line(f"l{i}", f"e{i}", a) for i, a in enumerate(four)], unmatched=[f"l{i}" for i in range(4)]), "SEK"])
  # Linked against unlinked, ignored rows, an IB (posted) and a reversed IB with its storno, a correction.
  entries = [
    entry("e-ib", "2026-01-01", source_type="opening_balance", number=1),
    entry("e-ib-old", "2025-01-01", source_type="opening_balance", number=1),
    entry("e-ib-rev", "2026-01-01", status="reversed", source_type="opening_balance", number=2),
    entry("e-storno", "2026-01-02", source_type="storno", number=3),
    entry("e-corr", "2026-02-01", source_type="correction", number=4),
    entry("e-pay", "2026-02-15", number=5),
    entry("e-split", "2026-02-20", number=6),
    entry("e-draft", "2026-02-21", status="draft", number=7),
    entry("e-open", "2026-03-01", number=8),
  ]
  lines = [
    line("l01", "e-ib", 10000.004),
    line("l02", "e-ib-old", 9000),
    line("l03", "e-ib-rev", 500.005),
    line("l04", "e-storno", -500.005),
    line("l05", "e-corr", -12.345),
    line("l06", "e-pay", -637.885),
    line("l07", "e-pay", 0.001),
    line("l08", "e-split", 250.125),
    line("l09", "e-draft", 99),
    line("l10", "e-open", 34.565),
    line("l11", "e-open", -0.005),
    line("l12", "e-pay", 637.884, account="2440"),
  ]
  txs = [
    tx("t01", -637.884, journal_entry_id="e-pay"),
    tx("t02", 250.125, tx_date="2026-02-20"),
    tx("t03", 1234.567, ignored=True),
    tx("t04", -12.345, tx_date="2026-02-01"),
    tx("t05", 0.004),
    tx("t06", 100, tx_date="2025-12-30"),
    tx("t07", -40.01, tx_date="2025-12-31", journal_entry_id="e-open"),
    tx("t08", 77.777, tx_date="2025-06-01", journal_entry_id="e-ib-old"),
  ]
  links = [{"company_id": COMPANY, "transaction_id": "t02", "journal_entry_id": "e-split", "role": "bank_line"}]
  cases.append([status_tables(txs, entries, lines, links, unmatched=["l05", "l10", "l11"]), "SEK"])
  cases.append([status_tables(txs, entries, lines, links, unmatched=[]), "SEK"])
  # Reconciled to the öre: every row linked, totals agree.
  ok_entries = [entry("a1", "2026-03-01", number=1), entry("a2", "2026-03-02", number=2)]
  ok_lines = [line("m1", "a1", 100.005), line("m2", "a1", -0.004), line("m3", "a2", -50.5)]
  ok_txs = [tx("u1", 100.001, journal_entry_id="a1"), tx("u2", -50.5, journal_entry_id="a2")]
  cases.append([status_tables(ok_txs, ok_entries, ok_lines, unmatched=[]), "SEK"])
  # Offsetting unmatched rows: zero difference, not reconciled.
  cases.append([status_tables([tx("v1", 10.005), tx("v2", -10.005)], [], []), "SEK"])
  # Negative sub-öre totals (signed zero through Math.round and roundOre).
  cases.append([status_tables([tx("w1", -0.004), tx("w2", 0.001)], [], []), "SEK"])
  cases.append([status_tables([tx("w1", -0.001)], [entry("z", "2026-03-01")], [line("z1", "z", -0.002)], unmatched=["z1"]), "SEK"])
  # A foreign account: lines with and without amount_in_currency (unconvertible), the RPC rows lack it (null total).
  fx_entries = [entry("f1", "2026-03-01", number=1), entry("f2", "2026-03-02", number=2), entry("f3", "2026-03-03", number=3)]
  fx_lines = [
    line("n1", "f1", 1150.5, currency="EUR", foreign=100.005),
    line("n2", "f2", -575.25, currency="EUR", foreign=-50.004),
    line("n3", "f3", 300, currency="SEK"),
  ]
  fx_txs = [tx("x1", 100.005, currency="EUR", journal_entry_id="f1"), tx("x2", -50.004, currency="EUR"), tx("x3", 12, currency="SEK")]
  cases.append([status_tables(fx_txs, fx_entries, fx_lines, unmatched=["n2"]), "EUR"])
  cases.append([status_tables(fx_txs, fx_entries, fx_lines[:2], unmatched=[]), "EUR"])
  cases.append([status_tables(fx_txs, fx_entries, fx_lines[:2], unmatched=["n2"]), "SEK"])
  # String amounts as a numeric column can arrive.
  cases.append(
    [
      status_tables([tx("s1", "-34.049"), tx("s2", "58.844")], [entry("q", "2026-03-01")], [line("q1", "q", "24.795"), line("q2", "q", 0)], unmatched=["q1"]),
      "SEK",
    ]
  )
  cases.append([status_tables([], [], []), "SEK"])
  return cases


def status_random_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  for i in range(400):
    with_ib = rng.random() < 0.4
    entries: list[dict[str, Any]] = []
    lines: list[dict[str, Any]] = []
    if with_ib:
      entries.append(entry(f"e{i}-ib", "2026-01-01", source_type="opening_balance", number=1))
      lines.append(line(f"l{i}-ib", f"e{i}-ib", round(rng.uniform(-50000, 50000), rng.choice((2, 3)))))
    n_entries = rng.randint(0, 8)
    for k in range(n_entries):
      eid = f"e{i}-{k}"
      status = rng.choices(("posted", "reversed", "draft"), (8, 1, 1))[0]
      source = rng.choices(("manual", "storno", "correction", "opening_balance"), (8, 1, 1, 0.3))[0]
      d = f"2026-0{rng.randint(1, 3)}-{rng.randint(1, 28):02d}" if rng.random() < 0.9 else "2025-12-15"
      entries.append(entry(eid, d, status=status, source_type=source, number=k + 2))
      for j in range(rng.randint(1, 3)):
        lines.append(line(f"l{i}-{k}{j}", eid, amt(rng) * rng.choice((1, -1)), account=rng.choices(("1930", "1930", "3001"))[0]))
    on_account = [e["id"] for e in entries if any(ln["journal_entry_id"] == e["id"] and ln["account_number"] == "1930" for ln in lines)]
    txs = []
    links = []
    for k in range(rng.randint(0, 10)):
      tid = f"t{i}-{k:02d}"
      linked = rng.choice(on_account) if on_account and rng.random() < 0.4 else None
      via_link = linked is not None and rng.random() < 0.3
      d = f"2026-0{rng.randint(1, 3)}-{rng.randint(1, 28):02d}" if rng.random() < 0.85 else "2025-12-20"
      amount: Any = amt(rng) * rng.choice((1, -1))
      if rng.random() < 0.1:
        amount = str(amount)
      txs.append(tx(tid, amount, tx_date=d, journal_entry_id=None if via_link else linked, ignored=rng.random() < 0.1))
      if via_link:
        links.append({"company_id": COMPANY, "transaction_id": tid, "journal_entry_id": linked, "role": "bank_line"})
    # What the RPC answers: lines on the account of posted, non-IB verifikat (which ones are unsettled is the RPC's
    # business; here a random half).
    posted = {e["id"] for e in entries if e["status"] == "posted" and e["source_type"] != "opening_balance"}
    candidates = [ln["id"] for ln in lines if ln["account_number"] == "1930" and ln["journal_entry_id"] in posted and rng.random() < 0.5]
    cases.append([status_tables(txs, entries, lines, links, unmatched=candidates), "SEK"])
  # The verifier's grid of four-term sums, through the status figures.
  for i in range(150):
    amounts = [round(rng.uniform(-100, 100), 3) for _ in range(4)]
    cases.append([status_tables([tx(f"g{i}-{k}", a) for k, a in enumerate(amounts)], [], []), "SEK"])
  return cases


def split_tables(tx_amount: Any, entries: list[dict[str, Any]], lines: list[dict[str, Any]], currency: str = "SEK") -> dict[str, Any]:
  row = {**tx("tx-1", tx_amount, currency=currency), "transaction_voucher_links": []}
  return {
    "transactions": [row],
    "bank_row_anchors": [],
    "transaction_voucher_links": [],
    "journal_entries": entries,
    "journal_entry_lines": sorted(lines, key=lambda ln: ln["id"]),
  }


def split_hand_cases() -> list[list[object]]:
  e2 = [entry("e1", "2026-03-01", number=11), entry("e2", "2026-03-02", number=12)]
  cases: list[list[object]] = [
    # The verifier's voucher: 637.88 and -612.845 net 25.03 in Node (25.035 exact would give 25.04).
    [
      split_tables(125.03, e2, [line("l1", "e1", 637.88), line("l2", "e1", -612.845), line("l3", "e2", 100)]),
      "tx-1",
      [{"journal_entry_id": "e1"}, {"journal_entry_id": "e2"}],
    ],
    [
      split_tables(125.04, e2, [line("l1", "e1", 637.88), line("l2", "e1", -612.845), line("l3", "e2", 100)]),
      "tx-1",
      [{"journal_entry_id": "e1"}, {"journal_entry_id": "e2"}],
    ],
    [
      split_tables(125.04, e2, [line("l1", "e1", 637.88), line("l2", "e1", -612.845), line("l3", "e2", 100)]),
      "tx-1",
      [{"journal_entry_id": "e1", "amount": 25.04}, {"journal_entry_id": "e2"}],
    ],
    [
      split_tables(125.03, e2, [line("l1", "e1", 637.88), line("l2", "e1", -612.845), line("l3", "e2", 100)]),
      "tx-1",
      [{"journal_entry_id": "e1", "amount": 25.035}, {"journal_entry_id": "e2"}],
    ],
    # Partial slices.
    [split_tables(150, e2, [line("l1", "e1", 100), line("l3", "e2", 100)]), "tx-1", [{"journal_entry_id": "e1", "amount": 50}, {"journal_entry_id": "e2"}]],
    # Refusals: no line on the account, no amount in the currency, zero, wrong direction, too large, sum mismatch.
    [split_tables(100, e2, [line("l1", "e1", 100), line("l3", "e2", 100, account="3001")]), "tx-1", [{"journal_entry_id": "e1"}, {"journal_entry_id": "e2"}]],
    [
      split_tables(100, e2, [line("l1", "e1", 1150, currency="EUR", foreign=100), line("l3", "e2", 50, currency="SEK")], currency="EUR"),
      "tx-1",
      [{"journal_entry_id": "e1"}, {"journal_entry_id": "e2"}],
    ],
    [
      split_tables(150, e2, [line("l1", "e1", 1150, currency="EUR", foreign=100.005), line("l3", "e2", 575, currency="EUR", foreign=49.996)], currency="EUR"),
      "tx-1",
      [{"journal_entry_id": "e1"}, {"journal_entry_id": "e2"}],
    ],
    [split_tables(100, e2, [line("l1", "e1", 100), line("l3", "e2", 100)]), "tx-1", [{"journal_entry_id": "e1", "amount": 0.004}, {"journal_entry_id": "e2"}]],
    [
      split_tables(100, e2, [line("l1", "e1", 100.004), line("l2", "e1", -100.001), line("l3", "e2", 100)]),
      "tx-1",
      [{"journal_entry_id": "e1"}, {"journal_entry_id": "e2"}],
    ],
    [
      split_tables(100, e2, [line("l1", "e1", -637.885), line("l3", "e2", 100)]),
      "tx-1",
      [{"journal_entry_id": "e1", "amount": 37.5}, {"journal_entry_id": "e2"}],
    ],
    [
      split_tables(100, e2, [line("l1", "e1", 25.035), line("l3", "e2", 100)]),
      "tx-1",
      [{"journal_entry_id": "e1", "amount": 25.05}, {"journal_entry_id": "e2"}],
    ],
    [
      split_tables(100, e2, [line("l1", "e1", 637.88), line("l2", "e1", -612.845), line("l3", "e2", 100)]),
      "tx-1",
      [{"journal_entry_id": "e1", "amount": 25.045}, {"journal_entry_id": "e2"}],
    ],
    [
      split_tables(125.035, e2, [line("l1", "e1", 637.88), line("l2", "e1", -612.845), line("l3", "e2", 100)]),
      "tx-1",
      [{"journal_entry_id": "e1"}, {"journal_entry_id": "e2"}],
    ],
    [
      split_tables(-125.03, e2, [line("l1", "e1", -637.88), line("l2", "e1", 612.845), line("l3", "e2", -100)]),
      "tx-1",
      [{"journal_entry_id": "e1"}, {"journal_entry_id": "e2"}],
    ],
    [
      split_tables(-125.03, e2, [line("l1", "e1", -637.88), line("l2", "e1", 612.845), line("l3", "e2", -100)]),
      "tx-1",
      [{"journal_entry_id": "e1", "amount": -25.03}, {"journal_entry_id": "e2", "amount": -100}],
    ],
    [split_tables(1, e2, [line("l1", "e1", 1), line("l3", "e2", 1)]), "tx-1", [{"journal_entry_id": "e1"}, {"journal_entry_id": "e2"}]],
    # Entry refusals.
    [
      split_tables(
        100, [entry("e1", "2026-03-01", number=11), entry("e2", "2026-03-02", status="reversed", number=12)], [line("l1", "e1", 50), line("l3", "e2", 50)]
      ),
      "tx-1",
      [{"journal_entry_id": "e1"}, {"journal_entry_id": "e2"}],
    ],
    [
      split_tables(
        100, [entry("e1", "2026-03-01", number=11), entry("e2", "2026-03-02", status="draft", number=None)], [line("l1", "e1", 50), line("l3", "e2", 50)]
      ),
      "tx-1",
      [{"journal_entry_id": "e1"}, {"journal_entry_id": "e2"}],
    ],
    [split_tables(100, e2, [line("l1", "e1", 50)]), "tx-1", [{"journal_entry_id": "e1"}, {"journal_entry_id": "e9-missing-entry"}]],
  ]
  return cases


def split_random_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  for i in range(500):
    n = rng.randint(2, 4)
    sign = rng.choice((1, -1))
    entries = [entry(f"e{k}", f"2026-03-0{k + 1}", number=k + 1) for k in range(n)]
    lines: list[dict[str, Any]] = []
    nets: list[float] = []
    for k in range(n):
      parts = [amt(rng, 2000) for _ in range(rng.randint(1, 3))]
      if len(parts) > 1 and rng.random() < 0.5:
        parts[-1] = -round(parts[-1] * rng.uniform(0.1, 0.9), 3)
      for j, p in enumerate(parts):
        lines.append(line(f"l{k}{j}", f"e{k}", round(sign * p, 3)))
      nets.append(sign * sum(parts))
    allocations: list[dict[str, Any]] = []
    for k in range(n):
      a: dict[str, Any] = {"journal_entry_id": f"e{k}"}
      if rng.random() < 0.3:
        a["amount"] = round(nets[k] * rng.choice((1, 0.5, 1.0001)), rng.choice((2, 3)))
      allocations.append(a)
    total = round(sum(nets), rng.choice((2, 3)))
    if rng.random() < 0.2:
      total = round(total + rng.choice((0.01, -0.01, 0.005, 1)), 3)
    cases.append([split_tables(total, entries, lines), "tx-1", allocations])
  return cases


def split_held_cases(cases: list[list[Any]], rng: random.Random) -> list[list[object]]:
  """The split cases again with other rows holding some of the verifikat, by pointer or by slice: a part of the net, all of
  it, more than it, or an amount on another cash account or currency, which does not count."""
  out: list[list[object]] = []
  for tables, transaction_id, allocations in cases:
    rows, links = list(tables["transactions"]), []
    for k, e in enumerate(tables["journal_entries"]):
      if rng.random() < 0.4:
        continue
      net = sum(float(ln["debit_amount"]) - float(ln["credit_amount"]) for ln in tables["journal_entry_lines"] if ln["journal_entry_id"] == e["id"])
      for n in range(rng.randint(1, 2)):
        held = round(net * rng.choice((0.25, 0.5, 1, 1.2, -0.1)), rng.choice((2, 3)))
        holder = tx(f"held-{k}-{n}", held, currency=rng.choices(("SEK", "EUR"), (9, 1))[0])
        if rng.random() < 0.1:
          holder["cash_account_id"] = CASH_ACCOUNT
        if rng.random() < 0.5:
          rows.append({**holder, "journal_entry_id": e["id"]})
        else:
          link = {"company_id": COMPANY, "role": "bank_line", "transaction_id": holder["id"], "journal_entry_id": e["id"], "allocated_amount": held}
          links.append({**link, "transactions": {key: holder[key] for key in ("amount", "currency", "cash_account_id")}})
    out.append([{**tables, "transactions": rows, "transaction_voucher_links": links}, transaction_id, allocations])
  return out


def gl_tables(entries: list[dict[str, Any]], lines: list[dict[str, Any]], period_starts: list[str] | None = None) -> dict[str, Any]:
  return {
    "journal_entries": entries,
    "journal_entry_lines": sorted(lines, key=lambda ln: ln["id"]),
    "fiscal_periods": [{"company_id": COMPANY, "period_start": d} for d in (period_starts or [])],
  }


def gl_balance_cases(rng: random.Random) -> list[list[object]]:
  four = [-34.049, 58.844, -44.369, 59.069]
  e1 = [entry("e1", "2026-03-01")]
  cases: list[list[object]] = [
    [gl_tables(e1, [line(f"l{i}", "e1", a) for i, a in enumerate(four)]), "1930", {}],
    [gl_tables(e1, [line("l1", "e1", 637.88), line("l2", "e1", -612.845)]), "1930", {}],
    [gl_tables(e1, [line("l1", "e1", -0.004)]), "1930", {}],
    [gl_tables([], []), "1930", {}],
    [gl_tables(e1, [line("l1", "e1", "24.795"), line("l2", "e1", None)]), "1930", {}],
  ]
  for i in range(300):
    entries = []
    lines = []
    for k in range(rng.randint(1, 6)):
      eid = f"e{k}"
      entries.append(entry(eid, f"2026-0{rng.randint(1, 4)}-{rng.randint(1, 28):02d}", status=rng.choices(("posted", "reversed", "draft"), (8, 1, 1))[0]))
      for j in range(rng.randint(1, 4)):
        lines.append(line(f"l{k}{j}", eid, amt(rng) * rng.choice((1, -1)), account=rng.choice(("1930", "1930", "1630"))))
    opts: dict[str, Any] = {}
    if rng.random() < 0.3:
      opts["cutoffDate"] = "2026-03-15"
    if rng.random() < 0.3:
      opts["fromDate"] = "2026-02-01"
    if rng.random() < 0.2:
      opts["beforeDate"] = "2026-04-01"
    cases.append([gl_tables(entries, lines), "1930", opts])
  return cases


def opening_floor_cases(rng: random.Random) -> list[list[object]]:
  ib = [entry("ib1", "2026-01-01", source_type="opening_balance"), entry("ib2", "2026-01-01", source_type="opening_balance", number=2)]
  cases: list[list[object]] = [
    [gl_tables(ib, [line("l1", "ib1", 637.88), line("l2", "ib1", -612.845)], ["2026-01-01"]), "1930", "2026-12-31"],
    [
      gl_tables(ib, [line("l1", "ib1", -34.049), line("l2", "ib2", 58.844), line("l3", "ib1", -44.369), line("l4", "ib2", 59.069)], ["2026-01-01"]),
      "1930",
      "2026-12-31",
    ],
    [gl_tables(ib, [line("l1", "ib1", 100)], []), "1930", "2026-12-31"],
    [gl_tables(ib, [line("l1", "ib1", 100)], ["2026-01-01"]), "1930", "2025-12-31"],
    [gl_tables([], [], ["2026-01-01"]), "1930", "2026-12-31"],
    [gl_tables([entry("mid", "2026-06-01", source_type="opening_balance")], [line("l1", "mid", 5)], ["2026-01-01"]), "1930", "2026-12-31"],
  ]
  for i in range(250):
    entries = []
    lines = []
    starts = ["2025-01-01", "2026-01-01"] if rng.random() < 0.8 else ["2026-01-01"]
    for k in range(rng.randint(1, 5)):
      eid = f"ib{k}"
      d = rng.choice(("2025-01-01", "2026-01-01", "2026-01-01", "2026-05-01"))
      entries.append(
        entry(eid, d, status=rng.choices(("posted", "reversed"), (9, 1))[0], source_type=rng.choices(("opening_balance", "manual"), (5, 1))[0], number=k + 1)
      )
      for j in range(rng.randint(1, 4)):
        lines.append(line(f"l{k}{j}", eid, amt(rng, 50000) * rng.choice((1, -1)), account=rng.choice(("1930", "1930", "2081"))))
    cases.append([gl_tables(entries, lines, starts), "1930", rng.choice(("2026-12-31", "2026-03-31", "2025-06-30"))])
  return cases


def record(tmp: str, name: str, export: str, cases: list[list[object]]) -> None:
  inputs = Path(tmp) / f"{name}.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}, ensure_ascii=False))
  subprocess.run(
    ["node", str(RUN), "parity:reconciliation_oracle.ts", export, str(inputs), "--out", str(OUT / f"{name}.expected.json.gz"), *CONDITIONS],
    check=True,
    env=dict(os.environ),
  )


def record_figures(tmp: str) -> None:
  """The status, split and gl-balance figures (a separate seed, so the fixtures above re-record unchanged)."""
  rng = random.Random(20261118)
  # What the pin added draws from its own seed, so the gl-balance cases stay the same.
  added = random.Random(20261222)
  record(tmp, "reconciliation_status", "reconciliationStatus", status_args(status_hand_cases() + status_random_cases(rng), added))
  splits = split_hand_cases() + split_random_cases(rng)
  record(tmp, "link_split", "linkSplitDryRun", splits + split_held_cases(splits[:20] + splits[-250:], added))
  record(tmp, "gl_balance", "glAccountBalance", gl_balance_cases(rng))
  record(tmp, "opening_balance_floor", "glOpeningBalanceFloor", opening_floor_cases(rng))


def main() -> None:
  rng = random.Random(20261117)
  OUT.mkdir(parents=True, exist_ok=True)
  with tempfile.TemporaryDirectory() as tmp:
    out = OUT / "find_exact_covering_set.expected.json.gz"
    inputs = Path(tmp) / "cases.json"
    cases = hand_cases() + random_cases(rng)
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}, ensure_ascii=False))
    subprocess.run(
      ["node", str(RUN), "src/lib/reconciliation/covering-set.ts", "findExactCoveringSet", str(inputs), "--out", str(out), *CONDITIONS],
      check=True,
      env=dict(os.environ),
    )
    out = OUT / "linked_voucher_pick.expected.json.gz"
    inputs = Path(tmp) / "pick_cases.json"
    pick_cases = pick_hand_cases() + pick_random_cases(rng)
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in pick_cases]}, ensure_ascii=False))
    subprocess.run(
      ["node", str(RUN), "parity:reconciliation_oracle.ts", "linkedVoucherPick", str(inputs), "--out", str(out), *CONDITIONS],
      check=True,
      env=dict(os.environ),
    )
    record_figures(tmp)


if __name__ == "__main__":
  main()
