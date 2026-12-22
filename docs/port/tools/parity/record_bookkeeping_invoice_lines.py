"""Re-record bookkeeping.api.06's and bookkeeping.delta.21's parity fixtures from Accounted (PLAN §6.2, the customer-invoice verifikat).

  docs/port/tools/parity/setup.sh                                          # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_invoice_lines.py      # writes the *.expected.json.gz files

Covers, through bookkeeping_invoice_lines_oracle.ts: buildInvoiceRegistrationLines, buildCreditNoteLines,
buildInvoiceCashLines, buildInvoiceCashPartialLines and the ROT/RUT share's recognition and carry lines over seeded
invoices (mixed rates, negative rows, revenue overrides, periodiseringar, ROT / RUT /
grön teknik rows with discounts, foreign currencies with and without a rate or *_sek twins, header-only invoices,
goods deliveries, dimension bags, bank amounts around the öre band); buildInvoicePaymentLines over invoices
with and without what 1510 carries; buildInvoicePaymentClearingLines and buildInvoiceMatchClearingLines over seeded bank/invoice pairs; and the owner values (DEDUCTION_TYPE_LABELS,
ACCOUNT_RUTA). ledgerLineAmountIn / ledgerLineSideAmountIn are recorded directly. The inputs are seeded, so a
re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
BOOKKEEPING = HERE.parents[3] / "services/api/src/api/tests/parity/bookkeeping"
ORACLE = "parity:bookkeeping_invoice_lines_oracle.ts"
LEDGER = "src/lib/bookkeeping/ledger-line-amount.ts"
SEED = 20261118

FORMS = ["enskild_firma", "aktiebolag", "ideell_forening", "ekonomisk_forening"]
TREATMENTS = ["standard_25", "reduced_12", "reduced_6", "reverse_charge", "export", "exempt", "reverse_charge_domestic", "outside_scope"]
RATES = [25, 12, 6, 0]
WORK_TYPES = ["BYGG", "EL", "STAD", "INSTALLATION_SOLCELLER", "INSTALLATION_LAGRING", "INSTALLATION_LADDPUNKT", None]
BAGS = [None, {}, {"1": "KS01"}, {"6": "P001"}, {"1": "KS02", "6": "P002"}]


def _money(rng: random.Random) -> float:
  kind = rng.randrange(5)
  if kind == 0:
    return float(rng.randint(1, 50000))
  if kind == 1:
    return rng.randint(1, 10**6) / 100
  if kind == 2:
    return rng.choice((10.005, 0.5, 33.33, 1234.56, 987.65, 1.005, 2.675, 99.995))
  if kind == 3:
    return rng.randint(1, 10**5) / 1000
  return float(rng.randint(100, 20000))


def _item(rng: random.Random, i: int, sign: int) -> dict[str, object]:
  rate = rng.choice(RATES)
  qty = rng.choice((1, 2, 3, 0.5))
  price = _money(rng)
  discount = rng.choice((None, None, 0, 10, 20))
  line_total = round(qty * price * (1 - (discount or 0) / 100), 2)
  if rng.random() < 0.1:
    line_total = -line_total  # rabatt / avrundning row
  vat = round(line_total * rate / 100, 2)
  item: dict[str, object] = {
    "id": f"item-{i}",
    "sort_order": i,
    "description": "Rad",
    "quantity": sign * qty,
    "unit_price": price,
    "line_total": sign * line_total,
    "vat_rate": rate if rng.random() > 0.05 else None,
    "vat_amount": sign * vat,
  }
  if discount is not None:
    item["discount_percent"] = discount
  if rng.random() < 0.1:
    item["line_type"] = "text"
  if rng.random() < 0.2:
    item["revenue_account"] = rng.choice(("3041", "3740", "2897", "3011"))
  if rng.random() < 0.25:
    kind = rng.choice(("rot", "rut", "gron_teknik"))
    item["deduction_type"] = kind
    item["work_type"] = rng.choice(WORK_TYPES)
    if rng.random() < 0.7:
      item["deduction_amount"] = sign * (rng.randint(0, 20000) if rng.random() < 0.5 else round(abs(line_total) * 0.3, 2))
  if rng.random() < 0.15:
    item["accrual_period_start"] = "2026-01-01"
    item["accrual_period_end"] = "2026-12-31"
    if rng.random() < 0.5:
      item["accrual_balance_account"] = rng.choice(("2970", "2990"))
  bag = rng.choice(BAGS)
  if bag is not None:
    item["dimensions"] = bag
  return item


def _invoice(rng: random.Random, sign: int = 1) -> dict[str, object]:
  currency = rng.choice(("SEK", "SEK", "SEK", "EUR", "USD", None))
  rate = rng.choice((None, 11.5, 10.25, 0, 9.3)) if currency not in ("SEK", None) else rng.choice((None, None, 1))
  items = [_item(rng, i, sign) for i in range(rng.randint(0, 4))]
  subtotal = round(sum(float(it["line_total"]) for it in items if it.get("line_type") != "text"), 2) if items else sign * _money(rng)  # type: ignore[arg-type]
  vat = round(sum(float(it["vat_amount"]) for it in items if it.get("line_type") != "text"), 2) if items else sign * round(subtotal * 0.25 * sign, 2)  # type: ignore[arg-type]
  total = round(subtotal + vat, 2)
  invoice: dict[str, object] = {
    "id": "0f6c1d2e-aaaa-bbbb-cccc-1234567890ab",
    "invoice_number": rng.choice(("1001", "KR-7", None)),
    "currency": currency,
    "exchange_rate": rate,
    "vat_treatment": rng.choice(TREATMENTS),
    "subtotal": subtotal,
    "subtotal_sek": rng.choice((None, round(subtotal * 11.5, 2))) if currency not in ("SEK", None) else rng.choice((None, subtotal)),
    "vat_amount": vat,
    "vat_amount_sek": rng.choice((None, round(vat * 11.5, 2))) if currency not in ("SEK", None) else None,
    "total": total,
    "total_sek": rng.choice((None, round(total * 11.5, 2))) if currency not in ("SEK", None) else rng.choice((None, total)),
    "items": items,
  }
  if rng.random() < 0.3:
    invoice["delivery_country"] = rng.choice(("NO", "DE"))
  bag = rng.choice(BAGS)
  if bag is not None:
    invoice["default_dimensions"] = bag
  if rng.random() < 0.5:
    invoice["deduction_total"] = round(sum(float(it.get("deduction_amount") or 0) for it in items), 2)  # type: ignore[arg-type]
  return invoice


def _outstanding_invoice(rng: random.Random) -> dict[str, object]:
  """An invoice as the mark-paid doors read it, with what 1510 carries near its remainder at the rate, or unread."""
  invoice = _invoice(rng)
  total = float(invoice["total"])  # type: ignore[arg-type]
  paid = rng.choice((None, 0, round(total / 3, 2)))
  remaining = rng.choice((None, 0, total, round(total - (paid or 0), 2), float(round(total))))
  invoice["paid_amount"], invoice["remaining_amount"] = paid, remaining
  if rng.random() < 0.6:
    left = remaining or total - (paid or 0)
    sek = left * (float(invoice["exchange_rate"] or 11.5) if invoice["currency"] not in ("SEK", None) else 1)  # type: ignore[arg-type]
    invoice["carried_sek"] = round(sek + rng.choice((0, 0.01, -0.44, 0.5, -0.02, 1.2, 40)), 2)
  return invoice


def _tx(rng: random.Random) -> dict[str, object]:
  currency = rng.choice(("SEK", "SEK", "EUR", "USD"))
  amount = rng.choice((1, -1)) * _money(rng)
  return {
    "amount": amount,
    "amount_sek": None if currency == "SEK" or rng.random() < 0.5 else round(amount * 11.4967, 2),
    "currency": currency,
    "exchange_rate": None if currency == "SEK" else rng.choice((None, 11.4967, 10)),
  }


def _clearing_invoice(rng: random.Random) -> dict[str, object]:
  currency = rng.choice(("SEK", "SEK", "EUR", "USD"))
  total = _money(rng)
  paid = rng.choice((None, 0, round(total / 3, 2)))
  remaining = rng.choice((None, total, round(total - (paid or 0), 2), round(total + rng.choice((0.25, -0.44, 0.5)), 2)))
  return {
    "currency": currency,
    "exchange_rate": None if currency == "SEK" and rng.random() < 0.8 else rng.choice((None, 11.3, 11.6, 0, 1e6, 10)),
    "remaining_amount": remaining,
    "total": total,
    "paid_amount": paid,
    "invoice_number": rng.choice(("1001", None)),
    "customer": rng.choice((None, {"name": "Kund AB"}, {"name": None})),
    "default_dimensions": rng.choice((None, {"6": "P1"}, "junk")),
    **({} if rng.random() < 0.5 else {"carried_sek": rng.choice((None, round((remaining or total) * (1 if currency == "SEK" else 11.3) + rng.choice((0, 0.01, -0.44, 3)), 2)))}),
  }


def _clearing_pair(rng: random.Random) -> list[dict[str, object]]:
  """A bank row and an invoice, half of them near each other, so excesses, fees and öre fall inside their bands."""
  tx, invoice = _tx(rng), _clearing_invoice(rng)
  if rng.random() < 0.5:
    owed = float(invoice["remaining_amount"] or invoice["total"])  # type: ignore[arg-type]
    tx["currency"], tx["exchange_rate"] = invoice["currency"], invoice["exchange_rate"]
    tx["amount"] = round(owed * rng.choice((1, 1, 0.985, 0.95, 1.2)) + rng.choice((0, 0, 0.44, 5, 9.99, 10, -0.3)), 2)
    tx["amount_sek"] = None if invoice["currency"] == "SEK" or rng.random() < 0.5 else round(float(tx["amount"]) * 11.4967, 2)  # type: ignore[arg-type]
  return [tx, invoice]


def _ledger_line(rng: random.Random) -> dict[str, object]:
  line: dict[str, object] = {
    "debit_amount": rng.choice((0, 100, "250.50", None, "0", 1e-9)),
    "credit_amount": rng.choice((0, 75.25, "12", None)),
  }
  if rng.random() < 0.7:
    line["currency"] = rng.choice(("SEK", "EUR", "USD", None))
  if rng.random() < 0.7:
    line["amount_in_currency"] = rng.choice((None, 10, -10, "9.5", "abc", 0))
  return line


def record(export: str, cases: list[list[object]], out: str, module: str = ORACLE) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": [{"args": args} for args in cases]}, f, ensure_ascii=False)
  subprocess.run(["node", str(RUN), "--conditions", "react-server", module, export, f.name, "--out", str(BOOKKEEPING / out)], check=True)


def main() -> None:
  rng = random.Random(SEED)
  record("ownerValues", [[]], "api06_owner_values.expected.json.gz")
  record("registration", [[_invoice(rng), rng.choice(FORMS), rng.choice((None, None, "EXT-9")), rng.choice((None, None, {"deferAccruals": False}, {"deferAccruals": True}))] for _ in range(500)], "invoice_registration_lines.expected.json.gz")
  record("creditNote", [[_invoice(rng, -1), rng.choice(FORMS), rng.choice((None, "A-42")), rng.choice((None, None, {"deductionBookedSek": 0}, {"deductionBookedSek": 1500}, {"deductionBookedSek": 1e6}))] for _ in range(400)], "invoice_credit_note_lines.expected.json.gz")
  cash_cases = []
  for _ in range(500):
    invoice = _invoice(rng)
    near = round(float(invoice["total"]) + rng.choice((0, 0.44, -0.56, 1, -1.2, 0.01, 7.5, 40, -20)), 2)  # type: ignore[arg-type]
    cash_cases.append(
      [
        invoice,
        rng.choice(FORMS),
        rng.choice((None, "Kund AB")),
        rng.choice(("1930", "1940")),
        rng.choice((None, near, round(near), 0)),
        rng.choice((None, None, "2420", "3740")),
        rng.choice((None, None, {"feeAccount": "6570"}, {"deferDeductionShare": True}, {"deferDeductionShare": True, "feeAccount": "6570"})),
      ]
    )
  record("cash", cash_cases, "invoice_cash_lines.expected.json.gz")
  partial_cases = []
  for _ in range(500):
    invoice = _invoice(rng)
    if rng.random() < 0.7:
      invoice["currency"], invoice["exchange_rate"] = "SEK", None
      invoice["items"] = [{k: v for k, v in it.items() if k not in ("deduction_type", "deduction_amount")} for it in invoice["items"]]  # type: ignore[attr-defined]
      invoice.pop("deduction_total", None)
    total = float(invoice["total"])  # type: ignore[arg-type]
    prior = round(total * rng.choice((0, 0, 0.25, 0.3333, 0.8)), 2)
    amount = rng.choice((round(total / 7, 2), round(total - prior, 2), 0.01, round(total * 0.1, 2), total * 2, 0))
    partial_cases.append([invoice, rng.choice(FORMS), {"priorPaid": prior, "amount": amount}, rng.choice((None, "Kund AB")), "1930"])
  record("cashPartial", partial_cases, "invoice_cash_partial_lines.expected.json.gz")
  share_cases = [[_invoice(rng), rng.choice(FORMS), rng.choice((None, 0, 100, 1500, 1e6))] for _ in range(500)]
  record("deductionShare", share_cases, "invoice_deduction_share_lines.expected.json.gz")
  payment_cases = []
  for _ in range(800):
    invoice = _outstanding_invoice(rng)
    part = rng.choice((None, None, None, round(float(invoice["total"]) / 3, 2), float(round(float(invoice["total"])))))  # type: ignore[arg-type]
    payment_cases.append([invoice, rng.choice((None, "Kund AB")), rng.choice(("1930", "1940")), rng.choice((None, None, 0, 13.6, -25.5)), part])
  record("payment", payment_cases, "invoice_payment_lines.expected.json.gz")
  overpayment, fee = (None, None, "2420", "3740"), (None, None, "6570")
  record(
    "clearing",
    [
      [*_clearing_pair(rng), "Inbetalning kundfaktura", rng.choice((None, None, 95.6938, 100, 0)), rng.choice(("1930", "1940")), rng.choice(overpayment), rng.choice(fee)]
      for _ in range(1200)
    ],
    "invoice_payment_clearing_lines.expected.json.gz",
  )
  record(
    "matchClearing",
    [[*_clearing_pair(rng), rng.choice((None, 100)), rng.choice(("1930", "1940")), rng.choice(overpayment), rng.choice(fee)] for _ in range(400)],
    "invoice_match_clearing_lines.expected.json.gz",
  )
  record(
    "ledgerLineAmountIn", [[_ledger_line(rng), rng.choice(("SEK", "EUR", "USD"))] for _ in range(400)], "ledger_line_amount_in.expected.json.gz", LEDGER
  )
  record(
    "ledgerLineSideAmountIn",
    [[_ledger_line(rng), rng.choice(("SEK", "EUR", "USD")), rng.choice(("debit", "credit"))] for _ in range(400)],
    "ledger_line_side_amount_in.expected.json.gz",
    LEDGER,
  )
  record("documentCurrency", [[code] for code in (None, "", "SEK", "eur", "EUR")], "ledger_document_currency.expected.json.gz", LEDGER)


if __name__ == "__main__":
  main()
