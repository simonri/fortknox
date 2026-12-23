"""bookkeeping.api.14's pure functions against Node: the own-rows business events of
`src/lib/bookkeeping/bank-line-business-events.ts` and `mappingRuleAccount` of `bank-leg.ts`
(docs/port/tools/parity/record_bookkeeping_api14.py)."""

from typing import Any

from api.bookkeeping.bank_leg import mapping_rule_account
from api.bookkeeping.bank_line_business_events import bank_line_booking_business_event, inbox_item_booking_business_event, own_rows_storno_business_event

_KEYS = {"linkBasis": "link_basis", "inboxItemId": "inbox_item_id", "documentId": "document_id"}


def _context(context: dict[str, Any]) -> dict[str, Any]:
  return {_KEYS[key]: value for key, value in context.items()}


def test_bank_line_booking_event_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("bookkeeping/api14_bank_line_booking_event.expected.json.gz")
  assert_parity(bank_line_booking_business_event, fixture, args=lambda a: [a[0], _context(a[1])])


def test_inbox_item_booking_event_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("bookkeeping/api14_inbox_item_booking_event.expected.json.gz")
  assert_parity(inbox_item_booking_business_event, fixture, args=lambda a: [a[0], a[1], _context(a[2])])


def test_own_rows_storno_event_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("bookkeeping/api14_own_rows_storno_event.expected.json.gz")
  assert_parity(own_rows_storno_business_event, fixture, args=lambda a: [a[0]["type"], a[0]["id"], a[1], a[2]])


def test_mapping_rule_account_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(mapping_rule_account, parity_fixture("bookkeeping/api14_mapping_rule_account.expected.json.gz"))
