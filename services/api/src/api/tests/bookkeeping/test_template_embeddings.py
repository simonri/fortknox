"""Port of src/lib/bookkeeping/__tests__/template-embeddings.test.ts (2 cases): the keyword matcher returns a list,
with and without an entity type. (The TS awaited the synchronous matcher; the await has no counterpart.)"""

from api.bookkeeping.booking_templates import find_matching_templates
from api.tests.fixtures.accounted_rows import make_transaction


class TestTemplateKeywordMatching:
  def test_returns_keyword_based_matches(self) -> None:
    results = find_matching_templates(make_transaction(description="SPOTIFY", amount=-109))
    assert isinstance(results, list)

  def test_accepts_entity_type_parameter(self) -> None:
    results = find_matching_templates(make_transaction(description="SPOTIFY", amount=-109), "enskild_firma")
    assert isinstance(results, list)
