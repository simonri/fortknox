"""banking.api.07 against Accounted (fixtures from docs/port/tools/parity/record_banking_api07.py): categorize-core.ts'
buildDuplicateBookingClaim (the duplicate-guard refusal's Swedish claim text), the early-ported external-id.ts
helpers of the bank-import duplicate preview (normalizeImportedDescription, contentBucketKey, descriptionsBridge) and
direct-booking.ts' booksWithoutReview."""

from decimal import Decimal
from typing import Any

from api.money import to_double
from api.transactions.categorize_core import build_duplicate_booking_claim
from api.transactions.direct_booking import books_without_review
from api.transactions.external_id import content_bucket_key, descriptions_bridge, normalize_imported_description


def _doubles(value: Any) -> Any:
  """The recorded numbers as the JS numbers the callers pass (the harness revives them as Decimals)."""
  if isinstance(value, Decimal):
    return to_double(value)
  if isinstance(value, dict):
    return {k: _doubles(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_doubles(v) for v in value]
  return value


def test_duplicate_booking_claim_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(build_duplicate_booking_claim, parity_fixture("banking/duplicate_booking_claim.expected.json.gz"), args=_doubles)


def test_normalize_imported_description_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(normalize_imported_description, parity_fixture("banking/normalize_imported_description.expected.json.gz"))


def test_content_bucket_key_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(content_bucket_key, parity_fixture("banking/content_bucket_key.expected.json.gz"), args=_doubles)


def test_descriptions_bridge_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(descriptions_bridge, parity_fixture("banking/descriptions_bridge.expected.json.gz"))


def test_books_without_review_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(books_without_review, parity_fixture("banking/books_without_review.expected.json.gz"), args=_doubles)
