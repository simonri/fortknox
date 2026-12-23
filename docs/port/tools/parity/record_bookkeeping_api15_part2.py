"""Re-record the parity pins of bookkeeping.api.15 part 2.

  docs/port/tools/parity/setup.sh                                    # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_api15_part2.py   # writes the *.expected.json.gz files

Covers skatteverket-share.ts, sql-posting-business-events.ts, supplier-debt-lines.ts, supplier-invoice-business-events.ts,
supplier-invoice-line-totals.ts, supplier-invoice-rest-status.ts, and supplierInvoiceReverseChargeAccountConflict of
supplier-invoice-registration-lines.ts over every cost account a momsdeklaration ruta reads. The grids are fixed or
seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import random
import tempfile
from itertools import product
from pathlib import Path

from record_bookkeeping_api15 import BASES, LIB, ORACLE, record
from record_bookkeeping_delta19_owner_values import OUT


def main() -> None:
  rng = random.Random(1502)

  def out(name: str) -> Path:
    return OUT / f"api15_{name}.expected.json.gz"

  # skatteverket-share.ts
  deductions = [
    {},
    *[
      {"deduction_total": total, **reclaimed}
      for total, reclaimed in product(
        (3000, 2999.6, "1234.56", 0, None, "x", -5, 0.015),
        ({}, {"deduction_reclaimed_total": 0}, {"deduction_reclaimed_total": 1000}, {"deduction_reclaimed_total": "0.01"}, {"deduction_reclaimed_total": 9999}, {"deduction_reclaimed_total": "y"}),
      )
    ],
  ]
  item_sets = [
    [],
    [{"request_status": "paid", "decided_amount": 2999}],
    [{"request_status": "partially_paid", "decided_amount": 2000}],
    [{"request_status": "partially_paid", "decided_amount": "2000.005"}],
    [{"request_status": "partially_paid", "decided_amount": None}],
    [{"request_status": "partially_paid", "decided_amount": 2000}, {"request_status": "paid", "decided_amount": 1000}],
    [{"request_status": "partially_paid", "decided_amount": 0.1}, {"request_status": "partially_paid", "decided_amount": 0.2}],
  ]
  settled = [[invoice, items] for invoice, items in product(deductions, item_sets)]
  open_share = [[invoice, paid] for invoice, paid in product(deductions, (0, 0.1, 1000.005, 3000, 5000))]
  live = [
    [{**invoice, **status}, outstanding, paid]
    for invoice, status, outstanding, paid in product(deductions, ({"status": "paid"}, {"status": "sent"}, {}), (0, 100.1, 3000), (None, 0, 0.2, 2000))
  ]
  dated = [None, "2025-05-09", "2025-05-10", "2025-06-01"]
  by_invoice = [
    [
      [
        {"id": f"inv-{i}", **invoice, "payout_items": None if i % 7 == 0 else [{**item, "settlement_entry_date": dated[(i + n) % 4]} for n, item in enumerate(items)]}
        for i, (invoice, items) in enumerate(product(deductions, item_sets))
      ],
      *as_of,
    ]
    for as_of in ([], ["2025-05-09"], ["2025-05-10"], ["2024-01-01"])
  ]

  # sql-posting-business-events.ts
  bases = [b for b in BASES if b] + [{"link_basis": "user_confirmed", "link_evidence": {"note": "n"}}]
  rows = [
    {"id": "tx-1", "date": "2026-03-10", "amount": amount, "currency": currency, "amount_sek": sek, "exchange_rate": rate}
    for amount, (currency, sek, rate) in product((-50, 1120.5), (("SEK", None, None), (None, None, None), ("EUR", 565.55, None), ("EUR", None, 11.3), ("EUR", None, None)))
  ]
  bulk = [[row, {"linkBasis": b, **t}] for row, b, t in product(rows, bases, ({}, {"templateId": None}, {"templateId": "tpl-1"}))]
  facts = [
    {"kind": kind, "invoiceId": "inv-1", "partyId": "party-1", "amount": amount, "invoice": {"currency": currency, "remaining_amount": remaining, "total": total}}
    for kind, amount, currency, (remaining, total) in product(
      ("customer_invoice", "supplier_invoice"),
      (1000, 1750, -600, 0.5),
      ("SEK", "EUR", None),
      ((1000, 1000), (1750.4, 2000), (1751, 1751), (None, 1000.99), (-600.5, -600.5), (1749.005, 1749)),
    )
  ]
  settled_amounts = [[f, currency] for f, currency in product(facts, ("SEK", "EUR", ""))]
  allocations = [[f, {"date": "2026-03-15", "currency": currency}, b] for f, currency, b in product(facts, ("SEK", "EUR", None), bases)]
  links = [
    [{"side": side, "invoiceId": "inv-1", "partyId": "party-1", "currency": currency, "remaining": remaining, "voucherDate": "2026-03-17"}, b]
    for side, currency, remaining, b in product(("customer", "supplier"), ("EUR", None), (1000, -12.34), bases)
  ]
  payouts = [
    [{"id": "claim-1", "employee_id": employee, "amount_sek": amount, "document_id": document}, {"payoutDate": "2026-03-21", "bankLine": bank_line}, b]
    for employee, amount, document, bank_line, b in product(("emp-1", None), (265, -500.5), ("doc-1", None), (True, False), bases)
  ]

  # supplier-debt-lines.ts
  debts = [
    None,
    [],
    *[
      [{"account": a, "amount": amount, **text} for a in accounts]
      for accounts, amount, text in product(
        (("2440",), ("2440", "2448", "2441")),
        (0.1, 1.005, 99.995, 12546.504, 0),
        ({}, {"description": None}, {"description": "   "}, {"description": "\ufeff Faktura 4411\u00a0 "}, {"description": "x" * 98 + "\U0001f4b3\U0001f4b3"}),
      )
    ],
  ]
  debt_accounts = ["2440", "2441", "2448", "2449", "2450", "2430", "1930", "244", "24400", "", "244a", "2440\n", "244٠", 2440, None]

  # supplier-invoice-business-events.ts
  invoices = [
    {"id": "si-1", "supplier_id": "sup-1", "invoice_date": "2026-04-01", "currency": currency, "total": total, "total_sek": sek, "vat_amount_sek": vat, "vat_treatment": treatment, "document_id": document}
    for (currency, total, sek), (vat, treatment), document in product(
      (("SEK", 1250, None), ("EUR", -100.5, -1130.63), ("EUR", 100, 1130)), ((250, "standard_25"), (-25.5, None), (0, "reverse_charge"), (None, "exempt")), ("doc-1", None)
    )
  ]
  contexts = [{**({"linkBasis": b} if b else {}), **inbox} for b, inbox in product([None, *bases], ({}, {"inboxItemId": None}, {"inboxItemId": "in-1"}))]
  documents = [[invoice, *context] for invoice, context in product(invoices, [[], *[[c] for c in contexts]])]
  stornos = [["si-1", "2026-04-02", b] for b in bases]
  legs = [
    [],
    [{"account_number": "2440", "debit_amount": 1250, "credit_amount": 0}, {"account_number": "1930", "debit_amount": 0, "credit_amount": 1250}],
    [{"account_number": "1930", "debit_amount": 0.1, "credit_amount": 0}, {"account_number": "1930", "debit_amount": 0, "credit_amount": 0.4}, {"account_number": "1930", "debit_amount": 0, "credit_amount": 1000.005}],
    [{"account_number": "1930", "debit_amount": 500, "credit_amount": 0}],
  ]
  payment_contexts = [[], [{}], *[[{"linkBasis": b, "settledAmount": s}] for b, s in product(bases, (None, 0, -100.5))]]
  payments = [
    [invoice, {"entry_date": "2026-04-03", "source_type": source, "lines": lines}, {"paymentAccount": account, "generated": generated, "bankLine": bank_line}, *context]
    for invoice, source, lines, (account, generated, bank_line), context in product(
      invoices[::4], ("supplier_invoice_paid", "supplier_invoice_cash_payment"), legs, (("1930", True, True), ("1930", False, False), (None, False, True), ("1940", True, False)), payment_contexts
    )
  ]

  # supplier-invoice-line-totals.ts
  def amount() -> float:
    return round(rng.uniform(-200, 5000), 2)

  line_sets = [[{"line_total": amount(), "vat_amount": amount()} for _ in range(rng.randint(0, 8))] for _ in range(200)] + [[{"line_total": 9.98, "vat_amount": 2.5}] * 120]
  gaps = [[total, lines] for lines in line_sets for total in (0, 1497, amount())]
  counts = [[n] for n in (-1, 0, 1, 2, 3, 7, 99, 120, 299, 300, 301, 1000)]
  exceeds = [[gap, n] for gap, n in product((0, 0.5, -0.5, 0.504, 0.505, 0.51, -0.51, 0.52, 1.1, 1.11, 2, 2.004, 2.01, -3), (0, 1, 2, 120, 1000))]
  gross = []
  for i in range(400):
    printed = [{"amount": amount(), "rate": rng.choice((0.25, 0.12, 0.06, 0, 0.19, 0.21)), "deductible": rng.random() < 0.7} for _ in range(rng.randint(1, 6))]
    lines = [
      {"description": f"rad {n}", "line_total": p["amount"] if n % 5 else rng.choice((0, 2 * p["amount"])), "unit_price": round(p["amount"] / rng.choice((1, 2, 3)), 2), "vat_amount": 1.23}
      for n, p in enumerate(printed)
    ]
    total = sum(p["amount"] for p in printed) + rng.choice((0, 0.38, -0.5, 0.52, 3))
    vat = sum(p["amount"] * p["rate"] / (1 + p["rate"]) for p in printed) + rng.choice((0, 0.01, -0.5, 0.6))
    gross.append([lines[1:] if i % 40 == 0 else lines, printed, round(total, 2), round(vat, 2)])

  # supplier-invoice-rest-status.ts
  rest = [
    [{"due_date": due, "remaining_amount": remaining, **credit, **approved}, "2026-07-15"]
    for due, remaining, credit, approved in product(
      ("2026-07-14", "2026-07-15", "2026-08-01", "2025-12-31"),
      (1000, 0, 0.004, 0.005, 0.01, -5),
      ({}, {"is_credit_note": None}, {"is_credit_note": False}, {"is_credit_note": True}),
      ({}, {"approved_at": None}, {"approved_at": "2026-07-02T08:00:00Z"}),
    )
  ]

  # supplierInvoiceReverseChargeAccountConflict
  numbers = [str(n) for n in range(4400, 4660)] + ["4010", "4011", "5420", "6110", "6540", "1930", "3740", "7210", "2645", "454", "45450", "", "454a"]
  treatments = ["standard_25", "exempt", "reverse_charge_domestic", "reverse_charge_eu_goods", "reverse_charge_eu_services", "reverse_charge_non_eu_services", "triangulation_eu_goods", "import_goods", "no_such_code", None]
  configured = [
    [{"account_number": number, "default_vat_treatment": treatment, "default_vat_rate": rate}]
    for number, treatment, rate in product(("4010", "4425", "4531", "4545", "4598", "5420", "6540", "1930"), treatments, (None, 0, 0.25, "0.12", 0.06, 0.2))
  ]
  conflicts = [[[number], []] for number in numbers] + [[["6110", chart[0]["account_number"]], chart] for chart in configured] + [[["4545", "4598"], []], [[], []]]

  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    share, sql, debt = f"{LIB}/skatteverket-share.ts", f"{LIB}/sql-posting-business-events.ts", f"{LIB}/supplier-debt-lines.ts"
    events, totals, status = f"{LIB}/supplier-invoice-business-events.ts", f"{LIB}/supplier-invoice-line-totals.ts", f"{LIB}/supplier-invoice-rest-status.ts"
    record(share, "skatteverketSettled", settled, out("skatteverket_settled"), t)
    record(share, "openSkatteverketShare", open_share, out("open_skatteverket_share"), t)
    record(share, "liveReceivableOutstanding", live, out("live_receivable_outstanding"), t)
    record(ORACLE, "settledByInvoiceCase", by_invoice, out("settled_by_invoice"), t)
    record(sql, "bulkBookedBankLineBusinessEvent", bulk, out("bulk_booked_bank_line_event"), t)
    record(sql, "batchAllocationSettledAmount", settled_amounts, out("batch_allocation_settled_amount"), t)
    record(sql, "batchAllocationBusinessEvent", allocations, out("batch_allocation_event"), t)
    record(sql, "voucherLinkKursdifferensBusinessEvent", links, out("voucher_link_event"), t)
    record(sql, "expensePayoutBusinessEvent", payouts, out("expense_payout_event"), t)
    record(debt, "supplierDebtLines", [[d] for d in debts], out("supplier_debt_lines"), t)
    record(debt, "supplierDebtTotal", [[d] for d in debts], out("supplier_debt_total"), t)
    record(debt, "isSupplierDebtAccount", [[a] for a in debt_accounts], out("is_supplier_debt_account"), t)
    record(events, "supplierInvoiceRegistrationBusinessEvent", documents, out("supplier_registration_event"), t)
    record(events, "supplierCreditNoteBusinessEvent", documents, out("supplier_credit_note_event"), t)
    record(events, "supplierInvoiceStornoBusinessEvent", stornos, out("supplier_storno_event"), t)
    record(events, "supplierInvoicePaymentBusinessEvent", payments, out("supplier_payment_event"), t)
    record(totals, "supplierInvoiceTotalsGap", gaps, out("supplier_totals_gap"), t)
    record(totals, "supplierInvoiceTotalsTolerance", counts, out("supplier_totals_tolerance"), t)
    record(totals, "exceedsSupplierInvoiceTotalsTolerance", exceeds, out("supplier_totals_exceeds"), t)
    record(totals, "readSupplierInvoiceLinesAsGross", gross, out("supplier_lines_as_gross"), t)
    record(status, "isOverduePayable", rest, out("is_overdue_payable"), t)
    record(status, "resolveUnsettledStatus", rest, out("resolve_unsettled_status"), t)
    record(ORACLE, "vatBoxes", [[]], out("vat_boxes"), t)
    record(ORACLE, "accountConflictCase", conflicts, out("reverse_charge_account_conflict"), t)


if __name__ == "__main__":
  main()
