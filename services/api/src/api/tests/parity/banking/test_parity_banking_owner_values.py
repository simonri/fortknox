"""The owner-module values banking.web.02 copied as stubs (RULINGS 2026-11-15 ruling 1), pinned to the TS:
api.invoices.service.MATCHABLE_INVOICE_STATUSES / MATCHABLE_SUPPLIER_INVOICE_STATUSES (lib/invoices/matchable-statuses.ts)
and OPEN_ROT_RUT_PAYOUT_STATUSES (lib/invoices/rot-rut-payout-matching.ts), which the transactions page reads filter on.
Recorded by docs/port/tools/parity/banking_owner_values_oracle.ts."""

from api.invoices.service import MATCHABLE_INVOICE_STATUSES, MATCHABLE_SUPPLIER_INVOICE_STATUSES, OPEN_ROT_RUT_PAYOUT_STATUSES


def owner_values() -> dict[str, object]:
  return {
    "MATCHABLE_INVOICE_STATUSES": list(MATCHABLE_INVOICE_STATUSES),
    "MATCHABLE_SUPPLIER_INVOICE_STATUSES": list(MATCHABLE_SUPPLIER_INVOICE_STATUSES),
    "OPEN_ROT_RUT_PAYOUT_STATUSES": list(OPEN_ROT_RUT_PAYOUT_STATUSES),
  }


def test_owner_values_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(owner_values, parity_fixture("banking/owner_values.expected.json.gz"))
