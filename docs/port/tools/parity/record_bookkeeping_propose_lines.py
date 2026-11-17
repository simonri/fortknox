"""Re-record bookkeeping.api.06's parity fixtures for the early-ported dialog proposals (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                          # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_propose_lines.py      # writes the *.expected.json.gz files

Covers, through bookkeeping_propose_lines_oracle.ts: proposeSendLines over seeded invoices and credit notes (the
invoice generator of record_bookkeeping_invoice_lines.py, all-text invoices, foreign invoices without a rate), and
proposePaymentLines over seeded invoices for both accounting methods with ROT/RUT deductions (reclaimed or not), prior
partial payments, öre totals with the company and per-invoice öresavrundning settings, kursdiffar and payment accounts;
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
    "paymentAccount": rng.choice((None, "1930", "1940", "")),
    "exchangeRateDifference": rng.choice((None, None, 0, 12.34, -7.5, 0.01)),
    "companyOreRounding": rng.choice((None, True, False)),
  }


def main() -> None:
  rng = random.Random(SEED)
  record("send", [[{"invoice": _send_invoice(rng), "entityType": rng.choice(FORMS)}] for _ in range(500)], "propose_send_lines.expected.json.gz", ORACLE)
  record("payment", [[_payment_input(rng)] for _ in range(800)], "propose_payment_lines.expected.json.gz", ORACLE)
  record(
    "sourceType", [[booked, method] for booked in (True, False) for method in ("accrual", "cash")], "propose_payment_source_type.expected.json.gz", ORACLE
  )


if __name__ == "__main__":
  main()
