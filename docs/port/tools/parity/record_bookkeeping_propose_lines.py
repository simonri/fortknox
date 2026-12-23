"""Re-record bookkeeping.api.06's parity fixtures for the early-ported dialog proposals (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                          # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_propose_lines.py      # writes the *.expected.json.gz files

Covers, through bookkeeping_propose_lines_oracle.ts: proposeSendLines over seeded invoices and credit notes (the
invoice generator of record_bookkeeping_invoice_lines.py, all-text invoices, foreign invoices without a rate), and
proposePaymentLines over seeded invoices for both accounting methods with ROT/RUT deductions (reclaimed or not), prior
partial payments, öre totals with the company and per-invoice öresavrundning settings, kursdiffar and payment accounts,
what 1510 carries (carried_sek), and the credit note of a two-step ROT/RUT invoice (deductionBookedSek);
and resolveInvoicePaymentSourceType. The inputs are seeded, so a re-record reproduces the files byte for byte.
"""

import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from record_bookkeeping_invoice_lines import FORMS, _invoice, record  # noqa: E402

ORACLE = "parity:bookkeeping_propose_lines_oracle.ts"
SEED = 20261119


def _send_invoice(rng: random.Random) -> dict[str, object]:
  credit = rng.random() < 0.3
  invoice = _invoice(rng, -1 if credit else 1)
  if credit:
    invoice["credited_invoice_id"] = "11111111-2222-3333-4444-555555555555"
  if rng.random() < 0.05 and invoice["items"]:
    for item in invoice["items"]:  # type: ignore[attr-defined]
      item["line_type"] = "text"
  return invoice


def _payment_input(rng: random.Random) -> dict[str, object]:
  invoice = _invoice(rng)
  total = float(invoice["total"])  # type: ignore[arg-type]
  if rng.random() < 0.3:
    invoice["total"] = total = round(total + rng.choice((0.25, 0.5, -0.5, 0.44, 0.01)), 2)
  invoice["customer_name"] = rng.choice((None, "Kund AB", ""))
  if rng.random() < 0.35:
    invoice["deduction_total"] = rng.choice((round(total * 0.3, 2), round(total * 0.15, 2), 0, 1000))
    if rng.random() < 0.4:
      invoice["deduction_reclaimed_total"] = rng.choice((0, round(total * 0.05, 2), 500))
  if rng.random() < 0.4:
    paid = rng.choice((0, round(total / 3, 2), round(total - 0.37, 2), round(total - 0.5, 2), total))
    invoice["paid_amount"] = paid
    if rng.random() < 0.5:
      invoice["remaining_amount"] = rng.choice((round(total - paid, 2), None, 0.44, 12.5))
  if rng.random() < 0.3:
    invoice["ore_rounding"] = rng.choice((True, False, None))
  return {
    "invoice": invoice,
    "accountingMethod": rng.choice(("accrual", "cash")),
    "entityType": rng.choice(FORMS),
    "paymentAccount": rng.choice(("1930", "1930", "1940", "1910")),
    "exchangeRateDifference": rng.choice((None, None, 0, 12.34, -7.5, 0.01)),
    "companyOreRounding": rng.choice((None, True, False)),
  }


def _carried_input(rng: random.Random) -> dict[str, object]:
  """An accrual payment of an invoice whose 1510 carries another SEK than the rate or the total says (carried_sek)."""
  payload = _payment_input(rng)
  payload["accountingMethod"] = "accrual"
  invoice: dict[str, object] = payload["invoice"]  # type: ignore[assignment]
  sek = float(invoice.get("total_sek") or float(invoice["total"]) * float(invoice.get("exchange_rate") or 1))  # type: ignore[arg-type]
  invoice["carried_sek"] = rng.choice((round(sek), round(sek + rng.choice((0.01, -0.01, 0.5, -0.44)), 2), round(sek, 2), None))
  if invoice["currency"] == "SEK" and rng.random() < 0.5:
    invoice["deduction_total"] = None
    remaining = round(float(invoice["total"]) * rng.random(), 2)  # type: ignore[arg-type]
    invoice["remaining_amount"] = remaining
    invoice["carried_sek"] = rng.choice((round(remaining), remaining, None))
  return payload


def _two_step_credit(rng: random.Random) -> dict[str, object]:
  """A credit note of a kontantmetod ROT/RUT invoice: deductionBookedSek is what its payout booked."""
  invoice = _invoice(rng, -1)
  invoice["credited_invoice_id"] = "11111111-2222-3333-4444-555555555555"
  return {"invoice": invoice, "entityType": rng.choice(FORMS), "deductionBookedSek": rng.choice((None, 0, 100, 1000.5))}


def main() -> None:
  rng = random.Random(SEED)
  record("send", [[{"invoice": _send_invoice(rng), "entityType": rng.choice(FORMS)}] for _ in range(500)], "propose_send_lines.expected.json.gz", ORACLE)
  record("payment", [[_payment_input(rng)] for _ in range(800)], "propose_payment_lines.expected.json.gz", ORACLE)
  record("payment", [[_carried_input(rng)] for _ in range(500)], "propose_payment_lines_carried.expected.json.gz", ORACLE)
  record("send", [[_two_step_credit(rng)] for _ in range(300)], "propose_send_lines_two_step_credit.expected.json.gz", ORACLE)
  record(
    "sourceType", [[booked, method] for booked in (True, False) for method in ("accrual", "cash")], "propose_payment_source_type.expected.json.gz", ORACLE
  )


if __name__ == "__main__":
  main()
