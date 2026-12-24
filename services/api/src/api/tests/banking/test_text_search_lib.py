"""Port of src/lib/transactions/__tests__/text-search.test.ts (4): the bank rows' free-text filter as SQL."""

from api.transactions.text_search import transaction_text_search_filter


class TestTransactionTextSearchFilter:
  def test_matches_description_or_merchant(self) -> None:
    assert transaction_text_search_filter(" Acme ") == ("(t.description ILIKE :search_term OR t.merchant_name ILIKE :search_term)", {"search_term": "%Acme%"})

  def test_matches_the_columns_a_caller_names_the_term_stripped_the_same_way(self) -> None:
    assert transaction_text_search_filter("Acme, AB", ["description", "merchant_name", "reference"]) == (
      "(t.description ILIKE :search_term OR t.merchant_name ILIKE :search_term OR t.reference ILIKE :search_term)",
      {"search_term": "%Acme  AB%"},
    )

  def test_is_none_for_a_term_under_two_characters_after_stripping(self) -> None:
    assert transaction_text_search_filter("A") is None
    assert transaction_text_search_filter("%,") is None

  def test_strips_the_filter_dsl_and_like_characters_a_term_could_inject_a_clause_with(self) -> None:
    found = transaction_text_search_filter("a,company_id.neq.x(*)%\\")
    assert found is not None
    assert found[1] == {"search_term": "%a company_id.neq.x%"}
