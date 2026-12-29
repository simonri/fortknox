"""What an SIE import will book, shown before it runs (generateImportPreview of src/lib/import/sie-import.ts)."""

from collections.abc import Mapping, Sequence
from typing import Any

from api.bookkeeping.line_balance import line_balance
from api.common.js_error import js_trim
from api.common.js_json import utf16_sort_key
from api.money import to_double
from api.sie.account_mapper import get_mapping_stats
from api.sie.effective_balances import get_effective_opening_balances

_DERIVED_ISSUE = {
  "severity": "info",
  "line": 0,
  "message": "Ingående balanser härleds från föregående års utgående balans (#UB -1): filen saknar #IB-poster för aktuellt räkenskapsår.",
}


def generate_import_preview(parsed: Mapping[str, Any], mappings: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
  """The ImportPreview under its TS keys. The opening balance is the one the import books, derived from #UB -1 when the file
  has no #IB 0 (issue #675); `openingBalanceTotal` is its debit side, since a balanced one nets to zero."""
  effective = get_effective_opening_balances(parsed)
  amounts = [to_double(balance["amount"]) for balance in effective["balances"]]
  balance = line_balance([{"debit_amount": max(amount, 0.0), "credit_amount": max(-amount, 0.0)} for amount in amounts])
  stats, mapping = parsed["stats"], get_mapping_stats(mappings)
  return {
    "companyName": parsed["header"]["companyName"],
    "orgNumber": parsed["header"]["orgNumber"],
    "fiscalYearStart": stats["fiscalYearStart"],
    "fiscalYearEnd": stats["fiscalYearEnd"],
    "accountCount": stats["totalAccounts"],
    "voucherCount": stats["totalVouchers"],
    "transactionLineCount": stats["totalTransactionLines"],
    "openingBalanceTotal": balance.total_debit,
    "trialBalance": {"totalDebit": balance.total_debit, "totalCredit": balance.total_credit, "isBalanced": balance.difference == 0},
    "mappingStatus": {key: mapping[key] for key in ("total", "mapped", "unmapped", "lowConfidence")},
    "excludedSystemAccounts": [],
    "voucherSeriesInFile": sorted({series for voucher in parsed["vouchers"] if (series := js_trim(voucher["series"] or ""))}, key=utf16_sort_key),
    "issues": [*parsed["issues"], dict(_DERIVED_ISSUE)] if effective["derivedFromPriorYearUB"] else parsed["issues"],
  }
