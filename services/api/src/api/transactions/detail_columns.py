"""The columns of one bank transaction read in full (port of src/lib/transactions/detail-columns.ts).

Both single-row doors select this one list, so they return the same fields: the v1 detail endpoint
(GET /api/v1/companies/{company_id}/transactions/{id}) and MCP gnubok_get_transaction. List reads stay minimal and keep
their own lists.

The bank's own words and ids ride here too: original_description is the bank's verbatim text, which a renamed title no
longer shows, and provider_transaction_id / end_to_end_id are the bank's ids for the row (a bank feed row's external_id is
derived from its content, never the bank's id). tests/banking/test_detail_columns.py names every other column and why it is
left out, so a new column is a decision, not a silent gap.

TRANSACTION_DETAIL_COLUMNS_BEFORE_MANAGED_PAYMENTS, the list for a database without stripe_managed_payments yet, has no
counterpart: a Fortknox deploy migrates before the code runs (as api.transactions.managed_payments).
"""

TRANSACTION_DETAIL_COLUMNS = (
  "id, date, value_date, description, original_description, amount, currency, amount_sek, reference, merchant_name, "
  + "counterparty_account, counterparty_iban, counterparty_org_number, billing_country, card_country, stripe_managed_payments, "
  + "instructed_amount, instructed_currency, "
  + "balance_after, is_enriched, journal_entry_id, invoice_id, supplier_invoice_id, "
  + "potential_invoice_id, potential_supplier_invoice_id, potential_journal_entry_id, potential_match_confidence, "
  + "is_business, category, receipt_id, document_id, exchange_rate, exchange_rate_date, transaction_method, title_edited_at, "
  + "external_id, provider_transaction_id, end_to_end_id, import_source, reconciliation_method, cash_account_id, "
  + "potential_match_method, created_at, updated_at"
)
