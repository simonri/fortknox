"""Record the invoicing.api.26 parity fixtures of the credit note refund and the refused ROT/RUT shares (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                      # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_invoicing_api26_refund_reclaim.py   # writes the *.expected.json.gz files

What decides a refund and books it: planCreditNoteRefund, creditNoteBookedOre and refundLedgerAmount
(lib/invoices/credit-note-refund-plan.ts), buildCreditNoteRefundLines and describeRefundFailure
(lib/invoices/refund-credit-note.ts). What a reclaim books: computeRefusedShares (lib/invoices/rot-rut-refused-shares.ts).
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/invoicing"
PLAN = "src/lib/invoices/credit-note-refund-plan.ts"
REFUND = "src/lib/invoices/refund-credit-note.ts"
SHARES = "src/lib/invoices/rot-rut-refused-shares.ts"

_AMOUNTS = [0, 0.004, 0.005, 0.01, 0.25, 1.005, 10.075, 99.99, 249.95, 999.75, 1000, 1000.25, 1234.56, 7000, 10000, 123456.78]
# plan_credit_note_refund rounds what is owed to whole öre.
_OWED = [a for a in _AMOUNTS if round(a, 2) == a]
_ENTRY = "44444444-4444-4444-8444-444444444444"


def plan_cases() -> list[list[Any]]:
  rng = random.Random(1435)
  out: list[list[Any]] = []
  for _ in range(1200):
    total = rng.choice(_AMOUNTS[4:])
    note = {
      "status": rng.choice(["sent"] * 8 + ["overdue", "draft", "cancelled", "credited"]),
      "journal_entry_id": rng.choice([_ENTRY] * 9 + [None]),
      "currency": rng.choice(["SEK"] * 8 + [None, "", " sek ", "EUR"]),
      "deduction_total": rng.choice([None, 0, 0, 0, 0, 3000]),
      "total": -total,
      "paid_amount": rng.choice([None, 0, 0, -total, -round(total / 3, 2), -0.01]),
    }
    original_total = rng.choice([total, total, total, round(total * 2, 2)])
    paid = rng.choice([original_total, original_total, original_total, 0, None, round(original_total * 0.7, 2), str(original_total)])
    original = rng.choice([{"total": original_total, "paid_amount": paid}] * 12 + [None])
    out.append([note, original, rng.choice([0, 0, 0, 0, total, round(total / 4, 2), 0.01])])
  return out


def ore_cases() -> list[list[Any]]:
  rng = random.Random(3740)
  out: list[list[Any]] = [[-1000, []]]
  for _ in range(700):
    total = -rng.choice([999.75, 1000.25, 1000, 999.5, 1000.49, 1234.56, 0.4])
    ore = round(round(-total) + total, 2)
    booked = rng.choice([ore, ore, ore, -ore, 0, round(ore + 0.01, 2)])
    credit = round(-total + rng.choice([ore, ore, ore, 0, 1]), 2)
    lines = [{"account_number": "1510", "debit_amount": rng.choice([0, None]), "credit_amount": rng.choice([credit, f"{credit:.2f}"])}]
    if booked:
      lines.append({"account_number": "3740", "debit_amount": max(booked, 0), "credit_amount": max(-booked, 0)})
    if rng.random() < 0.3:
      lines.append({"account_number": rng.choice(["3001", "2611", "1510", "3740"]), "debit_amount": rng.choice([0, 0.1, 800]), "credit_amount": 0})
    rng.shuffle(lines)
    out.append([rng.choice([total, f"{total:.2f}"]), lines])
  return out


def ledger_amount_cases() -> list[list[Any]]:
  return [[{"owed": owed, "settlesCredit": settles}, ore] for owed in _OWED for settles in (True, False) for ore in (0, 0.25, -0.25, 0.5, -0.5, -0.01, -1000)]


def _line(account: str, debit: float, credit: float, **extra: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, **extra}


_NOTES: list[dict[str, Any]] = [
  {"invoice_number": "K-1023", "customer": {"name": "Testkund AB"}, "default_dimensions": None},
  {"invoice_number": "K-1023", "customer": {"name": None}, "default_dimensions": {}},
  {"invoice_number": None, "customer": None, "default_dimensions": {"1": "KS1", "6": "P-7"}},
  {"invoice_number": "", "customer": {"name": ""}, "default_dimensions": {"1": " ", "6": 7}},
  {"invoice_number": "K-9", "customer": {"name": "Åsa & Söner"}, "default_dimensions": "6"},
]


def lines_cases() -> list[list[Any]]:
  rng = random.Random(1510)
  out: list[list[Any]] = [[note, owed, account] for note in _NOTES for owed in _OWED for account in ("1930", "1940", "1630")]
  for _ in range(1200):
    owed = rng.choice(_OWED[2:])
    amount = rng.choice([owed, owed, owed, round(owed / 2, 2), round(owed + 0.005, 3), round(owed + 0.01, 2), owed + 100, 0])
    credit = rng.choice([amount] * 8 + [round(amount + 0.01, 2), round(amount - 0.004, 3), 0])
    extra: dict[str, Any] = {}
    if rng.random() < 0.4:
      extra["line_description"] = rng.choice(["Utbetalt till kund", ""])
    if rng.random() < 0.4:
      extra["dimensions"] = rng.choice([{"6": "P1"}, {}])
    debit_account = rng.choice(["1510"] * 9 + ["1513", "3001"])
    credit_account = rng.choice(["1930"] * 9 + ["1510", "1513"])
    lines = [_line(debit_account, amount, 0, **extra)]
    if rng.random() < 0.3:
      part = round(credit / 3, 2)
      lines += [_line(credit_account, 0, part), _line("1940", 0, round(credit - part, 3))]
    else:
      lines.append(_line(credit_account, 0, credit, **extra))
    rng.shuffle(lines)
    out.append([rng.choice(_NOTES), owed, "1930", lines])
  return [*out, [_NOTES[0], 100, "1930", []]]


def failure_cases() -> list[list[Any]]:
  candidate = {"journal_entry_id": _ENTRY, "entry_date": "2026-03-02", "voucher": "A12", "source_type": "manual"}
  failures: list[dict[str, Any]] = [
    *({"code": "CREDIT_NOTE_REFUND_UNSUPPORTED", "details": {"reason": r}} for r in ("not_issued", "not_booked", "foreign_currency", "rot_rut", "no_original")),
    *({"code": "CREDIT_NOTE_REFUND_LINES_INVALID", "details": {"reason": r}} for r in ("debit_not_receivable", "credit_on_receivable")),
    {"code": "CREDIT_NOTE_REFUND_NOTHING_OWED", "details": {"refunded": 1000, "credit_used": 0}},
    *({"code": "CREDIT_NOTE_REFUND_EXCEEDS_OWED", "details": {"owed": owed, "amount": owed + 1}} for owed in _OWED),
    *({"code": "CREDIT_NOTE_REFUND_ORE_LEFT", "details": {"owed": owed, "amount": 1}} for owed in _OWED),
    {"code": "CREDIT_NOTE_REFUND_LIKELY_BOOKED", "details": {"candidates": [candidate, {**candidate, "voucher": None}], "amount": 1000}},
    {"code": "INVOICE_PAID_LINES_UNBALANCED", "details": {"total_debit": 1, "total_credit": 2}},
    {"code": "INVOICE_PAID_NO_FISCAL_PERIOD", "details": {"payment_date": "2026-03-02"}},
    {"code": "PERIOD_LOCKED", "details": {"payment_date": "2026-03-02", "reason": "company_lock_date"}},
    {"code": "CREDIT_NOTE_REFUND_RACE"},
  ]
  return [[{"ok": False, **failure}] for failure in failures]


def shares_cases() -> list[list[Any]]:
  rng = random.Random(1513)
  out: list[list[Any]] = [[{"requested_total": 0, "decided_total": 0, "decided_at": "2026-05-10"}, []]]
  for _ in range(1500):
    requested = [rng.choice(_AMOUNTS[3:]) for _ in range(rng.choice([1, 1, 2, 3, 4]))]
    decided = [rng.choice([a, 0, round(a / 2, 2), round(a * 0.75, 3), a + 1]) for a in requested]
    total = round(sum(requested), 3)
    decided_total = rng.choice([round(sum(min(d, r) for d, r in zip(decided, requested)), 3)] * 6 + [0, -1, None, round(total - 0.01, 2), round(total - 0.004, 3)])
    unknown = rng.random() < 0.25
    items = [
      {
        "id": f"item-{n}",
        "invoice_id": f"invoice-{n}",
        "requested_amount": rng.choice([r, str(r)]),
        "decided_amount": None if unknown and rng.random() < 0.6 else rng.choice([d, str(d)]),
      }
      for n, (r, d) in enumerate(zip(requested, decided))
    ]
    request = {
      "requested_total": rng.choice([total, str(total)]),
      "decided_total": decided_total,
      "decided_at": rng.choice(["2026-05-10T08:00:00Z"] * 12 + [None]),
    }
    out.append([request, items])
  return out


def _record(module: str, export: str, all_cases: list[list[Any]], name: str) -> None:
  conditions = ["--conditions", "react-server"] if module == REFUND else []
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": [{"args": args} for args in all_cases]}, f)
  subprocess.run(["node", str(HERE / "run.mjs"), module, export, f.name, "--out", str(OUT / f"{name}.expected.json.gz"), *conditions], check=True)


def main() -> None:
  _record(PLAN, "planCreditNoteRefund", plan_cases(), "credit_note_refund_plan")
  _record(PLAN, "creditNoteBookedOre", ore_cases(), "credit_note_booked_ore")
  _record(PLAN, "refundLedgerAmount", ledger_amount_cases(), "credit_note_refund_ledger_amount")
  _record(REFUND, "buildCreditNoteRefundLines", lines_cases(), "credit_note_refund_lines")
  _record(REFUND, "describeRefundFailure", failure_cases(), "credit_note_refund_failure")
  _record(SHARES, "computeRefusedShares", shares_cases(), "rot_rut_refused_shares")


if __name__ == "__main__":
  main()
