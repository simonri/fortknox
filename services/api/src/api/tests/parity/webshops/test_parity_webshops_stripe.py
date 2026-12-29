"""Parity of the Stripe balance-transaction mapping with Accounted (recorded by docs/port/tools/parity/record_webshops_stripe.py): the
feed rows of 3,000 seeded balance transactions."""

from typing import Any

from api.stripe_payments.balance_rows import is_ledger_currency, map_balance_transaction, withheld_tax_of
from api.tests.webshops.stripe_fakes import stripe_object


def stripe_rows(txn: dict[str, Any], options: dict[str, bool]) -> dict[str, Any]:
  parsed = stripe_object(txn)
  rows = map_balance_transaction(
    "acct_1", parsed, managed_payments=options.get("managedPayments", False), keep_fee_whole=options.get("keepFeeWhole", False)
  )
  return {"ledgerCurrency": is_ledger_currency(parsed), "withheld": withheld_tax_of(parsed), "rows": rows}


def test_stripe_rows_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(stripe_rows, parity_fixture("webshops/stripeRows.expected.json.gz"), signed_zero=False)
