"""Port of src/lib/categories/__tests__/purchase-category-search.test.ts (11 cases). The names are the served ones, which
test_purchase_categories.py holds equal to the web's messages."""

from api.supplier_invoices.purchase_categories import PURCHASE_CATEGORY_CODES
from api.supplier_invoices.purchase_category_names import load_purchase_category_names
from api.supplier_invoices.purchase_category_search import build_purchase_category_search_index, fold_search_text, search_purchase_categories

SV = build_purchase_category_search_index(load_purchase_category_names("sv"))
EN = build_purchase_category_search_index(load_purchase_category_names("en"))


class TestFoldSearchText:
  def test_folds_case_diacritics_and_punctuation(self) -> None:
    assert fold_search_text("Tåg, buss och kollektivtrafik") == "tag buss och kollektivtrafik"
    assert fold_search_text("  IT-support  ") == "it support"
    assert fold_search_text("Kontorsmöbler & Inredning") == "kontorsmobler inredning"
    assert fold_search_text("Café") == "cafe"
    assert fold_search_text(" , ") == ""


class TestSearchPurchaseCategories:
  def test_ranks_the_name_hit_first_tax_finds_taxi_before_the_tax_advice_a_keyword_names(self) -> None:
    hits = search_purchase_categories(SV, "tax")
    assert hits[0] == "expense.travel.taxi"
    assert "expense.professional_services.tax_advice" in hits

  def test_matches_inside_a_compound(self) -> None:
    assert search_purchase_categories(SV, "kollektiv") == ["expense.travel.train"]

  def test_ignores_accents_and_case(self) -> None:
    assert search_purchase_categories(SV, "TAG")[0] == "expense.travel.train"
    assert search_purchase_categories(SV, "kontorsmobler") == ["expense.equipment.furniture"]

  def test_ignores_punctuation_in_the_name_and_the_query(self) -> None:
    assert search_purchase_categories(SV, "it-support")[0] == "expense.software.services"
    assert search_purchase_categories(SV, "it support")[0] == "expense.software.services"

  def test_needs_every_typed_word_to_match_in_any_order(self) -> None:
    assert search_purchase_categories(SV, "buss tåg") == ["expense.travel.train"]
    assert search_purchase_categories(SV, "taxi hotell") == []

  def test_finds_a_whole_group_by_its_name_in_display_order(self) -> None:
    assert search_purchase_categories(SV, "resor")[:7] == [
      "expense.travel.flight",
      "expense.travel.train",
      "expense.travel.taxi",
      "expense.travel.hotel",
      "expense.travel.car_rental",
      "expense.travel.meals",
      "expense.travel.other",
    ]

  def test_finds_a_category_by_a_keyword_the_name_does_not_carry_in_either_language(self) -> None:
    assert search_purchase_categories(SV, "stol") == ["expense.equipment.furniture"]
    assert search_purchase_categories(SV, "chair") == ["expense.equipment.furniture"]
    assert search_purchase_categories(EN, "stol") == ["expense.equipment.furniture"]
    # A keyword written for whole-word line matching ('=server') is plain text here.
    assert "expense.software.cloud_hosting" in search_purchase_categories(SV, "server")

  def test_matches_a_keyword_from_the_start_of_its_words_only(self) -> None:
    # 'ord' sits inside the furniture keywords 'bord' and 'skrivbord' but starts none of their words.
    assert "expense.equipment.furniture" not in search_purchase_categories(SV, "ord")

  def test_reads_the_english_names_in_the_english_index(self) -> None:
    assert search_purchase_categories(EN, "taxi")[0] == "expense.travel.taxi"
    assert search_purchase_categories(EN, "public transport")[0] == "expense.travel.train"
    assert search_purchase_categories(EN, "furniture")[0] == "expense.equipment.furniture"

  def test_answers_every_category_in_display_order_for_an_empty_query_and_nothing_for_a_miss(self) -> None:
    assert search_purchase_categories(SV, "") == list(PURCHASE_CATEGORY_CODES)
    assert search_purchase_categories(SV, "   ") == list(PURCHASE_CATEGORY_CODES)
    assert search_purchase_categories(SV, "zzzz") == []
