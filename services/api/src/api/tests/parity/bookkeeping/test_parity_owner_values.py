"""The owner-module values bookkeeping.api.02 copied as stubs (RULINGS 2026-11-15 ruling 1), pinned to the TS:
api.agent.service.NEEDS_DOC_SOURCE_TYPES (lib/worklist/types.ts) and api.invoices.service.NON_ISSUED_INVOICE_STATUSES
(lib/invoices/matchable-statuses.ts), and api.closing.service.DEFAULT_ACCOUNTS_BY_CATEGORY
(lib/bokslut/assets/asset-service.ts, copied by bookkeeping.api.03). Recorded by
docs/port/tools/parity/bookkeeping_owner_values_oracle.ts at b0b481b9d.

STANDARD_VOUCHER_SERIES_MAP was taken out of this recording by bookkeeping.delta.23: test_parity_api09.py records it at
f55bc8614, where the other owners' values change too (their delta chunks re-record this file)."""

from api.agent.service import NEEDS_DOC_SOURCE_TYPES
from api.closing.service import DEFAULT_ACCOUNTS_BY_CATEGORY
from api.invoices.service import NON_ISSUED_INVOICE_STATUSES


def owner_values() -> dict[str, object]:
  return {
    "NEEDS_DOC_SOURCE_TYPES": list(NEEDS_DOC_SOURCE_TYPES),
    "NON_ISSUED_INVOICE_STATUSES": list(NON_ISSUED_INVOICE_STATUSES),
    "DEFAULT_ACCOUNTS_BY_CATEGORY": [list(item) for item in DEFAULT_ACCOUNTS_BY_CATEGORY.items()],
  }


def test_owner_values_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(owner_values, parity_fixture("bookkeeping/owner_values.expected.json.gz"))
