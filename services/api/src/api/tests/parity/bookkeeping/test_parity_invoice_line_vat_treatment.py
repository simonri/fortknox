"""`api.bookkeeping.invoice_line_vat_treatment` against `src/lib/bookkeeping/invoice-line-vat-treatment.ts`: the VAT
treatment an invoice line books under, recorded from Node
(docs/port/tools/parity/record_bookkeeping_accruals_accounts.py)."""

from api.bookkeeping.invoice_line_vat_treatment import get_vat_treatment_for_rate, resolve_line_vat_treatment


def test_get_vat_treatment_for_rate_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(get_vat_treatment_for_rate, parity_fixture("bookkeeping/vat_treatment_for_rate.expected.json.gz"))


def test_resolve_line_vat_treatment_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(
    resolve_line_vat_treatment,
    parity_fixture("bookkeeping/resolve_line_vat_treatment.expected.json.gz"),
    args=lambda a: [a[0], None if repr(a[1]) == "UNDEFINED" else a[1]],
  )
