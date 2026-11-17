"""Port of src/lib/bookkeeping/__tests__/find-matching-templates-keywords.test.ts (2 cases)."""

from api.bookkeeping.booking_templates import find_matching_templates
from api.tests.fixtures.accounted_rows import make_transaction


def _top(description: str) -> str | None:
  matches = find_matching_templates(make_transaction(description=description, merchant_name=None, amount=-1230.97, mcc_code=None))
  return matches[0]["template"]["id"] if matches else None


class TestFindMatchingTemplatesKeywordMatching:
  def test_does_not_read_el_out_of_vercel_or_hotel(self) -> None:
    assert _top("Vercel Aug") != "premises_electricity"
    assert _top("HOTEL HANSSON K3667") != "premises_electricity"

  def test_still_matches_a_whole_word_short_keyword_and_the_long_ones(self) -> None:
    assert _top("Vattenfall el 2026-08") == "premises_electricity"
    assert _top("Fjärrvärme Göteborg Energi") == "premises_electricity"
