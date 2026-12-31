/**
 * Oracle for webshops.api.03: the feed rows of a Stripe balance transaction
 * (extensions/general/stripe/lib/transaction-sync.ts). Recorded by docs/port/tools/parity/record_webshops_stripe.py.
 */

import {
  isLedgerCurrency,
  mapBalanceTransaction,
  withheldTaxOf,
} from "@/extensions/general/stripe/lib/transaction-sync";

export function stripeRows(txn: any, options: any) {
  return {
    ledgerCurrency: isLedgerCurrency(txn),
    withheld: withheldTaxOf(txn),
    rows: mapBalanceTransaction("acct_1", txn, options),
  };
}
