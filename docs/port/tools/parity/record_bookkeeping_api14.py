"""Re-record the parity pins of bookkeeping.api.14's pure functions.

  docs/port/tools/parity/setup.sh                              # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_api14.py   # writes the *.expected.json.gz files

Covers bank-line-business-events.ts (bankLineBookingBusinessEvent, inboxItemBookingBusinessEvent,
ownRowsStornoBusinessEvent) over a grid of amounts, currencies, SEK ladders, documents and link bases, and bank-leg.ts'
mappingRuleAccount over every pair of a small account corpus; and invoice-business-events.ts, ledger-business-events.ts,
fx-settlement.ts and lib/posting/kinds.ts' kindForSourceType and isBusinessEventKind (part 2). The grids are fixed, so a re-record against the same
Accounted commit reproduces the files byte for byte.
"""

import tempfile
from itertools import product
from pathlib import Path

from record_bookkeeping_delta19_owner_values import OUT, record

BASES: list[object] = [
  None,
  {"link_basis": "user_created", "link_evidence": None},
  {"link_basis": "agent_proposed_human_approved", "link_evidence": {"pending_operation_id": "op-1", "score": 0.5}},
  {"link_basis": "system_derived", "link_evidence": {"score": 1}},
]
AMOUNTS = [-250.5, 0, 0.01, 1234.565, -99999.99]
SEK = [(None, None), (-2800.005, None), (None, 11.2345), (None, 0), (0, 10)]
CONTEXTS: list[dict[str, object]] = [
  {**({"linkBasis": basis} if basis else {}), **({"inboxItemId": "in-1"} if inbox else {}), **({"documentId": doc} if doc else {})}
  for basis, inbox, doc in product(BASES, (False, True), (None, "doc-1"))
]
ACCOUNTS = ["1930", "1940", "1686", "2890", "3001", "6212", "", "19300", None]

INVOICE_FIGURES: list[dict[str, object]] = [
  {"currency": "SEK", "exchange_rate": None, "total": 1250, "total_sek": None, "vat_amount": 250, "vat_amount_sek": None},
  {"currency": "SEK", "exchange_rate": None, "total": -1250.55, "total_sek": -1250.55, "vat_amount": -250.11, "vat_amount_sek": -250.11},
  {"currency": "EUR", "exchange_rate": 11.2345, "total": 1000.05, "total_sek": None, "vat_amount": 200.01, "vat_amount_sek": None},
  {"currency": "EUR", "exchange_rate": 11.2345, "total": -1000.05, "total_sek": -11235.068, "vat_amount": -200.01, "vat_amount_sek": -2247.015},
  {"currency": "EUR", "exchange_rate": None, "total": 1000, "total_sek": None, "vat_amount": 200, "vat_amount_sek": None},
  {"currency": "SEK", "exchange_rate": None, "total": 800, "total_sek": None, "vat_amount": None, "vat_amount_sek": None},
  {"currency": "SEK", "exchange_rate": None, "total": 0, "total_sek": 0, "vat_amount": 0, "vat_amount_sek": 0},
]
INVOICES: list[dict[str, object]] = [
  {"id": "inv-1", "customer_id": "cust-1", "invoice_date": "2026-03-10", "vat_treatment": treatment, **figures}
  for figures, treatment in product(INVOICE_FIGURES, ("standard_25", "reverse_charge", None))
]
BASIS_CONTEXTS: list[dict[str, object]] = [{"linkBasis": basis} if basis else {} for basis in BASES]
PAYMENT_LINES: list[list[dict[str, object]]] = [
  [{"account_number": "1930", "debit_amount": 1250.1, "credit_amount": 0}, {"account_number": "1510", "debit_amount": 0, "credit_amount": 1250.1}],
  [
    {"account_number": "1930", "debit_amount": 0.1},
    {"account_number": "1930", "debit_amount": 0.2},
    {"account_number": "1930", "credit_amount": 0.05},
    {"account_number": "1940", "debit_amount": 99},
  ],
  [{"account_number": "1930", "debit_amount": 0, "credit_amount": 500}, {"account_number": "2420", "debit_amount": 500, "credit_amount": 0}],
]
SOURCE_TYPES = [
  "manual", "storno", "correction", "opening_balance", "import", "system", "tax_account", "accrual", "currency_revaluation", "bank_transaction",
  "invoice_created", "invoice_paid", "invoice_cash_payment", "credit_note", "reminder_fee", "webshop_order", "pos_daily_sales", "stripe_payout",
  "supplier_invoice_registered", "supplier_invoice_paid", "supplier_invoice_cash_payment", "supplier_invoice_privately_paid", "supplier_credit_note",
  "inbox_item", "salary_payment", "expense_claim", "expense_payout", "vat_settlement", "year_end", "result_appropriation", "rot_rut_payout",
  "rot_rut_reclaim", "rot_rut_reclassification", "collection_settlement", "customer_loss", "counterparty_setoff", "no_such_type", "toString", "", None,
]  # fmt: skip
KINDS = [
  "ledger.manual", "ledger.k3_transition", "asset.impaired", "asset.impairment_reversed", "asset.depreciated", "asset.disposed",
  "expense.mileage_allowance", "payroll.vacation_liability_adjusted", "sale.customer_loss", "se.rot_rut.reclassified", "ledger", "sale.x", "", None, 1,
]  # fmt: skip


def record_part_2(t: Path) -> None:
  invoice, ledger = "src/lib/bookkeeping/invoice-business-events.ts", "src/lib/bookkeeping/ledger-business-events.ts"

  def out(name: str) -> Path:
    return OUT / f"api14_{name}.expected.json.gz"

  registration = [[i, c, {"userEditedLines": edited}] for i, c, edited in product(INVOICES, BASIS_CONTEXTS, (False, True))]
  record(invoice, "invoiceRegistrationBusinessEvent", registration, out("invoice_registration_event"), t)
  record(invoice, "creditNoteBusinessEvent", [[i, c] for i, c in product(INVOICES, BASIS_CONTEXTS)], out("credit_note_event"), t)
  payments = [
    [
      i,
      {"entry_date": "2026-04-01", "source_type": source, "lines": lines},
      {"paymentAccount": account, "generated": generated, "bankLine": generated},
      {**context, **({} if settled is None else {"settledAmount": settled})},
    ]
    for i, source, lines, account, generated, (context, settled) in product(
      INVOICES[::2],
      ("invoice_paid", "invoice_cash_payment"),
      PAYMENT_LINES,
      ("1930", None),
      (False, True),
      ((BASIS_CONTEXTS[0], None), (BASIS_CONTEXTS[1], -100.5), (BASIS_CONTEXTS[2], 1250)),
    )
  ]
  record(invoice, "invoicePaymentBusinessEvent", payments, out("invoice_payment_event"), t)
  manual = [
    [{**context, "entryDate": "2026-05-01", **({} if source is None else {"sourceType": source}), **extra}]
    for context, source, extra in product(
      BASIS_CONTEXTS, (None, "manual", "vat_settlement", "webshop_order", "no_such_type", ""), ({}, {"inboxItemId": "in-1", "documentId": "doc-1"})
    )
  ]
  record(ledger, "manualVoucherBusinessEvent", manual, out("manual_voucher_event"), t)
  handled = [{**context, "entryId": "je-1", "occurredOn": "2026-05-02"} for context in BASIS_CONTEXTS]
  record(ledger, "voucherStornoBusinessEvent", [[args] for args in handled], out("voucher_storno_event"), t)
  corrections = [[{**args, **extra}] for args, extra in product(handled, ({}, {"mappingVersion": "se.vat-rc-basis-fix@1"}))]
  record(ledger, "voucherCorrectionBusinessEvent", corrections, out("voucher_correction_event"), t)
  record(ledger, "sandboxSeedBusinessEvent", [[{"entryDate": "2026-05-03", "linkBasis": basis}] for basis in BASES[1:]], out("sandbox_seed_event"), t)
  kinds = "src/lib/posting/kinds.ts"
  record(kinds, "kindForSourceType", [[source] for source in SOURCE_TYPES], out("kind_for_source_type"), t)
  record(kinds, "isBusinessEventKind", [[kind] for kind in KINDS], out("is_business_event_kind"), t)
  outcomes = [
    [round(remaining * rate * share, 2), rate, remaining, side]
    for remaining, rate, share, side in product(
      (0, 0.01, 99.95, 1000, 12345.67), (1, 0.0712, 11.4, 11.12345), (0, 0.5, 0.9799, 0.98, 0.9801, 1, 1.0199, 1.02, 1.0201, 1.0999, 1.1, 1.1001, 2), ("customer", "supplier")
    )
  ]
  record("src/lib/bookkeeping/fx-settlement.ts", "fxSettlementOutcome", outcomes, out("fx_settlement_outcome"), t)


def main() -> None:
  bank = [
    [{"id": "tx-1", "date": "2026-03-10", "amount": amount, "currency": currency, "amount_sek": sek, "exchange_rate": rate, "document_id": doc}, context]
    for amount, currency, (sek, rate), doc, context in product(AMOUNTS, ("SEK", "eur", None), SEK, (None, "doc-tx"), CONTEXTS)
  ]
  inbox = [["in-9", "2026-04-01", context] for context in CONTEXTS]
  storno = [[{"type": kind, "id": "x-1"}, "2026-04-02", basis] for kind in ("transaction", "inbox_item") for basis in BASES[1:]]
  rules = [[{"debit_account": d, "credit_account": c}] for d, c in product(ACCOUNTS, ACCOUNTS)]
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    events = "src/lib/bookkeeping/bank-line-business-events.ts"
    record(events, "bankLineBookingBusinessEvent", bank, OUT / "api14_bank_line_booking_event.expected.json.gz", t)
    record(events, "inboxItemBookingBusinessEvent", inbox, OUT / "api14_inbox_item_booking_event.expected.json.gz", t)
    record(events, "ownRowsStornoBusinessEvent", storno, OUT / "api14_own_rows_storno_event.expected.json.gz", t)
    record("src/lib/bookkeeping/bank-leg.ts", "mappingRuleAccount", rules, OUT / "api14_mapping_rule_account.expected.json.gz", t)
    record_part_2(t)


if __name__ == "__main__":
  main()
