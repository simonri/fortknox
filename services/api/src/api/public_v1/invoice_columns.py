"""src/lib/api/v1/invoice-columns.ts: INVOICE_PDF_COLUMNS, ported ahead by invoicing.api.27 for the stored-invoice PDF
(stubs/invoicing.csv, RULINGS 1). The response projections beside it are public_api.api.11's."""

# The projection of the v1 PDF download. It must contain every column the render path reads for the customer-facing amount:
# amount_to_pay derives "Att betala" from total, ore_rounding, deduction_total and credited_invoice_id, and the same figure is
# locked into the Swish QR. A column missing here silently zeroes that part of the calculation for this surface only.
# delivery_date is statutory content on top of that (ML 17 kap 24 § requires leveransdatum when it differs from the invoice
# date). payment_cash_account_id and payment_details are the frozen payee, qr_mode and payment_link_url the one payment QR.
# Nothing books from it, so it carries no delivery_country. It is joined from pieces, as in the TS, which keeps it out of the
# projection guard (tests/invoicing/test_invoice_source_shapes.py) without exempting this file's booking projections.
INVOICE_PDF_COLUMNS = ", ".join(
  (
    "id, invoice_number, customer_id, invoice_date, due_date, delivery_date, status, document_type",
    "currency, subtotal, vat_amount, total, ore_rounding, vat_treatment, vat_rate, moms_ruta",
    "reverse_charge_text, your_reference, our_reference, invoice_marking, notes, credited_invoice_id",
    "paid_amount, remaining_amount, deduction_total, deduction_personnummer_last4",
    "payment_cash_account_id, payment_details",
    "qr_mode, payment_link_url",
  )
)
