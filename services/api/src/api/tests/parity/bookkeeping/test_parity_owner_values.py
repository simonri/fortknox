"""The owner-module values bookkeeping.api.02 copied as stubs (RULINGS 2026-11-15 ruling 1), pinned to the TS:
api.agent.service.NEEDS_DOC_SOURCE_TYPES (lib/worklist/types.ts) and api.invoices.service.NON_ISSUED_INVOICE_STATUSES
(lib/invoices/matchable-statuses.ts), plus the ported STANDARD_VOUCHER_SERIES_MAP with its key order, and api.closing.service.DEFAULT_ACCOUNTS_BY_CATEGORY
(lib/bokslut/assets/asset-service.ts, copied by bookkeeping.api.03). Recorded by
docs/port/tools/parity/bookkeeping_owner_values_oracle.ts."""

from api.agent.service import NEEDS_DOC_SOURCE_TYPES
from api.bookkeeping.voucher_series_resolver import STANDARD_VOUCHER_SERIES_MAP
from api.closing.service import DEFAULT_ACCOUNTS_BY_CATEGORY
from api.invoices.service import NON_ISSUED_INVOICE_STATUSES


def owner_values() -> dict[str, object]:
  return {
    "NEEDS_DOC_SOURCE_TYPES": list(NEEDS_DOC_SOURCE_TYPES),
    "NON_ISSUED_INVOICE_STATUSES": list(NON_ISSUED_INVOICE_STATUSES),
    "STANDARD_VOUCHER_SERIES_MAP": [list(item) for item in STANDARD_VOUCHER_SERIES_MAP.items()],
    "DEFAULT_ACCOUNTS_BY_CATEGORY": [list(item) for item in DEFAULT_ACCOUNTS_BY_CATEGORY.items()],
  }


def test_owner_values_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(owner_values, parity_fixture("bookkeeping/owner_values.expected.json.gz"))
