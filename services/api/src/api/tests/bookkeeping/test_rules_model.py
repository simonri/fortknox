"""Port of src/lib/rules/__tests__/model.test.ts (8 cases) against api.bookkeeping.rules_model."""

import re

from api.bookkeeping.rules_model import (
  RuleToken,
  alias_patterns,
  hits_until_auto,
  postgrest_filter_value,
  rule_category_account,
  rule_direction,
  rule_origin,
  rule_step,
  rule_then,
  rule_when,
)


class TestRulesModel:
  def test_maps_template_sources_to_origins_the_user_understands(self) -> None:
    assert rule_origin("user_approved") == "confirmation"
    assert rule_origin("auto_learned") == "repetition"
    assert rule_origin("sie_import") == "import"
    assert rule_origin("sni_default") == "system"

  def test_reads_the_direction_from_the_cash_side(self) -> None:
    assert rule_direction("6540", "1930") == "out"
    assert rule_direction("1930", "3001") == "in"
    assert rule_direction("1930", "1940") == "transfer"
    assert rule_direction("2440", "6540") == "unknown"

  def test_categorises_to_the_non_cash_account(self) -> None:
    assert rule_category_account({"debit_account": "6540", "credit_account": "1930"}) == "6540"
    assert rule_category_account({"debit_account": "1930", "credit_account": "3001"}) == "3001"

  def test_builds_when_and_then_tokens(self) -> None:
    row = {
      "counterparty_name": "google cloud emea",
      "debit_account": "6540",
      "credit_account": "1930",
      "vat_treatment": "reverse_charge",
      "category": "expense_software",
    }
    assert rule_when(row) == [RuleToken("counterparty", "google cloud emea"), RuleToken("direction", "out")]
    assert rule_then(row) == [RuleToken("account", "6540"), RuleToken("vat", "reverse_charge"), RuleToken("settlement", "1930")]

  def test_places_modes_on_the_ladder_and_counts_clean_hits_to_auto(self) -> None:
    assert rule_step("proposed") == 0
    assert rule_step("propose") == 1
    assert rule_step("paused") == 1
    assert rule_step("auto") == 2
    assert hits_until_auto({"occurrence_count": 3, "corrections": 0}) == 2
    assert hits_until_auto({"occurrence_count": 8, "corrections": 1}) == 0
    assert hits_until_auto({"occurrence_count": 2, "corrections": 3}) == 6

  def test_turns_aliases_into_safe_ilike_patterns_deduplicated_and_capped(self) -> None:
    patterns = alias_patterns(
      {"counterparty_name": "google cloud emea", "counterparty_aliases": ["GOOGLE CLOUD EMEA", "google*cloud,(emea)", "g", "Google Cloud EMEA Ltd"]}
    )
    # ilike is case-insensitive, so the first spelling of each alias survives as written.
    assert patterns == ["google cloud emea", "Google Cloud EMEA Ltd"]
    assert all(not re.search(r"[(),*%]", p) for p in patterns)


class TestPostgrestFilterValue:
  def test_quotes_the_value_so_reserved_characters_read_as_text(self) -> None:
    assert postgrest_filter_value("%booking.com%") == '"%booking.com%"'
    assert postgrest_filter_value("%Nunnan (Bageriet), Visby%") == '"%Nunnan (Bageriet), Visby%"'

  def test_escapes_quotes_and_backslashes_inside_the_value(self) -> None:
    assert postgrest_filter_value('a"b') == '"a\\"b"'
    assert postgrest_filter_value("a\\b") == '"a\\\\b"'
