"""Port of src/lib/categories/__tests__/propose-purchase-category.test.ts (73 cases): what an underlag bought, proposed
from the person's word, the booked history, the document's lines, a suggested account and the merchant kind, and the
alternatives a person choosing by hand is offered."""

from typing import Any

import pytest
from api.supplier_invoices.propose_purchase_category import (
  LINE_ALTERNATIVE_SHARE,
  LINE_DOMINANT_SHARE,
  MAX_PURCHASE_CATEGORY_ALTERNATIVES,
  STRONG_MIN_CLEAN_HITS,
  CounterpartyEvidence,
  PurchaseCategoryExtraction,
  PurchaseCategoryInput,
  PurchaseCategoryLineInput,
  category_of_line,
  dominant_line_category,
  line_category_shares,
  merchant_kind_of_supplier_name,
  propose_purchase_category,
  purchase_category_alternatives,
)
from api.supplier_invoices.purchase_categories import PURCHASE_CATEGORY_CODES, PurchaseCategoryAccountPack
from api.supplier_invoices.purchase_category_keywords import PURCHASE_CATEGORY_KEYWORDS


def line(description: str, line_total: float | None = None) -> PurchaseCategoryLineInput:
  return {"description": description} if line_total is None else {"description": description, "lineTotal": line_total}


def receipt(*lines: PurchaseCategoryLineInput, **extra: Any) -> PurchaseCategoryExtraction:
  return {"documentKind": "receipt", "lineItems": lines, **extra}


def booked(account: str, clean_hits: float) -> CounterpartyEvidence:
  return {"account": account, "cleanHits": clean_hits}


def answer(code: str, source: str, level: str = "Trolig") -> dict[str, str]:
  return {"code": code, "source": source, "level": level}


def other(code: str, source: str) -> dict[str, str]:
  return {"code": code, "source": source}


LEARNED: PurchaseCategoryInput = {"counterparty": booked("5611", 40), "extraction": receipt(line("Bensin 95", 600), merchantCategory="fuel")}
MIXED_BAG = receipt(line("Arbetshandskar", 119.2), line("Motorolja 5W-30", 319.2), line('Verktygslåda 19"', 399.2))


class TestThePersonDecidesFirst:
  def test_returns_the_persons_own_choice_over_any_evidence(self) -> None:
    assert propose_purchase_category({**LEARNED, "override": "expense.equipment.furniture"}) == answer("expense.equipment.furniture", "person", "Ditt val")

  def test_keeps_a_persons_choice_even_on_a_document_that_is_not_a_purchase(self) -> None:
    out = propose_purchase_category({"override": "expense.fees.authorities", "extraction": {"documentKind": "government_letter"}})
    assert out == answer("expense.fees.authorities", "person", "Ditt val")

  def test_ignores_an_override_that_is_not_a_code_of_the_taxonomy(self) -> None:
    out = propose_purchase_category({"override": "software", "counterparty": booked("6212", 12)})
    assert out == answer("expense.telecom.mobile", "counterparty", "Stark")


class TestItemOverrideThenSupplierInstructionThenLearnedProposal:
  def test_the_learned_proposal_stands_when_a_person_said_nothing(self) -> None:
    assert propose_purchase_category(LEARNED) == answer("expense.vehicle.fuel", "counterparty", "Stark")

  def test_a_persons_instruction_for_the_supplier_outranks_everything_learned_as_ditt_val(self) -> None:
    out = propose_purchase_category({**LEARNED, "supplierInstruction": "expense.equipment.tools"})
    assert out == answer("expense.equipment.tools", "instruction", "Ditt val")

  def test_a_persons_choice_on_the_single_item_outranks_the_supplier_instruction(self) -> None:
    out = propose_purchase_category({**LEARNED, "supplierInstruction": "expense.equipment.tools", "override": "expense.office.supplies"})
    assert out == answer("expense.office.supplies", "person", "Ditt val")

  def test_the_instruction_holds_even_on_a_document_that_is_not_a_purchase_like_the_item_choice(self) -> None:
    out = propose_purchase_category({"supplierInstruction": "expense.professional_services.audit", "extraction": {"documentKind": "other"}})
    assert out == answer("expense.professional_services.audit", "instruction", "Ditt val")

  def test_ignores_an_instruction_that_is_not_a_code_of_the_taxonomy(self) -> None:
    out = propose_purchase_category({**LEARNED, "supplierInstruction": "tools"})
    assert out is not None and out["source"] == "counterparty"

  def test_a_persons_own_words_on_this_underlag_outrank_the_suppliers_standing_instruction(self) -> None:
    meal: PurchaseCategoryInput = {
      "supplierInstruction": "expense.representation.staff",
      "extraction": receipt(line("Middag", 449), merchantCategory="restaurant"),
      "personNote": "Sen middag på kontoret",
    }
    # Never read for what it says: any words at all, whatever they are.
    assert propose_purchase_category(meal) is None
    assert propose_purchase_category({**meal, "personNote": "Lunch"}) is None
    # The instruction is still the first thing offered.
    assert purchase_category_alternatives(meal)[0] == other("expense.representation.staff", "instruction")
    # Blank words are no words: the instruction answers as before.
    assert propose_purchase_category({**meal, "personNote": "  "}) == answer("expense.representation.staff", "instruction", "Ditt val")
    # A choice made on this underlag is still the person's, words or not.
    out = propose_purchase_category({**meal, "override": "expense.representation.client"})
    assert out == answer("expense.representation.client", "person", "Ditt val")

  def test_words_on_an_underlag_with_no_instruction_leave_the_learned_proposal_as_it_was(self) -> None:
    assert propose_purchase_category({**LEARNED, "personNote": "Tankning"}) == answer("expense.vehicle.fuel", "counterparty", "Stark")


class TestNoPurchaseNoProposal:
  @pytest.mark.parametrize("document_kind", ["government_letter", "other"])
  def test_answers_none_for_a_document_that_is_not_a_purchase(self, document_kind: str) -> None:
    extraction: PurchaseCategoryExtraction = {"documentKind": document_kind, "lineItems": [line("Mobilabonnemang", 299)]}
    assert propose_purchase_category({"counterparty": booked("6212", 12), "extraction": extraction}) is None

  def test_answers_none_when_there_is_no_evidence_at_all(self) -> None:
    assert propose_purchase_category({}) is None
    assert propose_purchase_category({"extraction": receipt()}) is None


class TestTheCounterpartysBookedHistory:
  def test_is_stark_when_the_dominant_account_maps_to_one_category_and_the_history_is_clean(self) -> None:
    out = propose_purchase_category({"counterparty": booked("6212", STRONG_MIN_CLEAN_HITS)})
    assert out == answer("expense.telecom.mobile", "counterparty", "Stark")
    out = propose_purchase_category({"counterparty": booked("6530", 24)})
    assert out == answer("expense.professional_services.accounting", "counterparty", "Stark")

  def test_is_only_trolig_while_the_history_is_thin(self) -> None:
    out = propose_purchase_category({"counterparty": booked("6212", STRONG_MIN_CLEAN_HITS - 1)})
    assert out == answer("expense.telecom.mobile", "counterparty", "Trolig")

  def test_stays_stark_when_the_lines_agree_with_it(self) -> None:
    out = propose_purchase_category({"counterparty": booked("5611", 9), "extraction": receipt(line("Diesel", 812.4), merchantCategory="fuel")})
    assert out == answer("expense.vehicle.fuel", "counterparty", "Stark")

  def test_reads_a_company_sub_account_like_its_bas_main_account(self) -> None:
    assert propose_purchase_category({"counterparty": booked("6214", 5)}) is None
    out = propose_purchase_category({"counterparty": booked("6531", 5)})
    assert out == answer("expense.professional_services.accounting", "counterparty", "Stark")

  def test_gives_no_answer_from_history_alone_when_the_account_is_shared_by_several_categories(self) -> None:
    assert propose_purchase_category({"counterparty": booked("5410", 30)}) is None
    assert propose_purchase_category({"counterparty": booked("5420", 30)}) is None

  def test_ignores_an_account_that_says_nothing_about_what_was_bought(self) -> None:
    out = propose_purchase_category({"counterparty": booked("6990", 30), "extraction": receipt(line("Kontorsstol Markus", 1999))})
    assert out == answer("expense.equipment.furniture", "lines")


class TestMixedStoresTheLinesDecide:
  def test_clas_ohlson_booked_on_6110_for_years_but_this_receipt_is_a_drill(self) -> None:
    extraction = receipt(line("Bosch borrmaskin 18V", 1199.2), line("Bitsats 32 delar", 119.2), supplierName="Clas Ohlson AB")
    assert propose_purchase_category({"counterparty": booked("6110", 14), "extraction": extraction}) == answer("expense.equipment.tools", "lines")

  def test_clas_ohlson_on_the_shared_5410_the_lines_pick_one_of_its_categories_and_the_two_agree(self) -> None:
    extraction = receipt(line("Skrivbordslampa LED", 399.2), line("Förlängningssladd 3 m", 79.2))
    out = propose_purchase_category({"counterparty": booked("5410", 8), "extraction": extraction})
    assert out == answer("expense.equipment.furniture", "counterparty", "Stark")

  def test_biltema_oil_and_wiper_blades_are_vehicle_upkeep(self) -> None:
    lines = line("Motorolja 5W-30 4 l", 319.2), line("Torkarblad 2-pack", 199.2), line("Spolarvätska 4 l", 63.2)
    out = propose_purchase_category({"extraction": receipt(*lines, supplierName="Biltema Sweden AB")})
    assert out == answer("expense.vehicle.repairs", "lines")

  def test_biltema_a_bag_of_gloves_oil_and_a_toolbox_has_no_dominant_category_so_no_guess(self) -> None:
    assert propose_purchase_category({"counterparty": booked("5410", 8), "extraction": MIXED_BAG}) is None

  def test_amazon_the_mouse_decides_the_shipping_fee_does_not(self) -> None:
    out = propose_purchase_category({"extraction": receipt(line("Logitech MX Master 3S Wireless Mouse", 879.2), line("Frakt", 39.2))})
    assert out == answer("expense.equipment.hardware", "lines")

  def test_amazon_when_only_the_shipping_fee_is_recognised_the_rest_of_the_bag_is_unknown(self) -> None:
    assert propose_purchase_category({"extraction": receipt(line("Kindle Paperwhite 16 GB", 1599.2), line("Frakt", 39.2))}) is None

  def test_amazon_a_book_is_literature(self) -> None:
    out = propose_purchase_category({"extraction": receipt(line("Bok: Clean Code (häftad)", 389))})
    assert out == answer("expense.education.literature", "lines")


class TestLinesOnOrdinaryDocuments:
  def test_a_saas_invoice_says_subscription(self) -> None:
    lines = [line("Slack Pro, monthly subscription (5 seats)", 437.5)]
    out = propose_purchase_category({"extraction": {"documentKind": "supplier_invoice", "lineItems": lines}})
    assert out == answer("expense.software.saas", "lines")

  def test_a_newspaper_subscription_is_literature_the_thing_outranks_the_generic_word(self) -> None:
    out = propose_purchase_category({"extraction": receipt(line("Prenumeration Dagens Industri, tidning 12 mån", 1490))})
    assert out == answer("expense.education.literature", "lines")

  def test_a_hotel_bill_is_the_room_not_the_dinner_beside_it(self) -> None:
    out = propose_purchase_category({"extraction": receipt(line("Logi 2 nätter", 2142.86), line("Middag", 401.79), merchantCategory="hotel")})
    assert out == answer("expense.travel.hotel", "lines")

  def test_a_credit_note_is_weighed_by_the_size_of_its_lines_not_their_sign(self) -> None:
    lines = [line("Kreditering: Kontorsstol Markus", -1599.2)]
    out = propose_purchase_category({"extraction": {"documentKind": "credit_note", "lineItems": lines}})
    assert out == answer("expense.equipment.furniture", "lines")

  def test_counts_lines_when_the_document_has_no_amounts(self) -> None:
    out = propose_purchase_category({"extraction": receipt(line("Kaffe", 0), line("Mjölk", 0), line("Kanelbulle"))})
    assert out == answer("expense.personnel.refreshments", "lines")


class TestASuggestedAccount:
  def test_is_trolig_when_it_maps_to_one_category(self) -> None:
    assert propose_purchase_category({"suggestedAccount": "6530"}) == answer("expense.professional_services.accounting", "account")

  def test_decides_a_restaurant_receipt_that_the_merchant_kind_alone_cannot(self) -> None:
    out = propose_purchase_category({"suggestedAccount": "6071", "extraction": receipt(merchantCategory="restaurant")})
    assert out == answer("expense.representation.client", "account")

  def test_says_nothing_when_the_account_is_shared_and_nothing_else_helps(self) -> None:
    assert propose_purchase_category({"suggestedAccount": "5420"}) is None

  def test_ranks_below_the_lines(self) -> None:
    out = propose_purchase_category({"suggestedAccount": "6110", "extraction": receipt(line("Kontorsstol Markus", 1999))})
    assert out == answer("expense.equipment.furniture", "lines")


class TestTheMerchantKind:
  @pytest.mark.parametrize(
    ("kind", "code"),
    [
      ("taxi", "expense.travel.taxi"),
      ("parking", "expense.vehicle.parking"),
      ("fuel", "expense.vehicle.fuel"),
      ("hotel", "expense.travel.hotel"),
    ],
  )
  def test_a_kind_that_means_one_category(self, kind: str, code: str) -> None:
    assert propose_purchase_category({"extraction": receipt(merchantCategory=kind)}) == answer(code, "merchant_category")

  @pytest.mark.parametrize("kind", ["restaurant", "cafe", "grocery"])
  def test_alone_is_ambiguous(self, kind: str) -> None:
    assert propose_purchase_category({"extraction": receipt(merchantCategory=kind)}) is None

  def test_other_says_nothing(self) -> None:
    assert propose_purchase_category({"extraction": receipt(merchantCategory="other")}) is None

  def test_a_restaurant_booked_on_kost_och_logi_history_still_thin_is_a_meal_on_a_trip(self) -> None:
    history = booked("5831", STRONG_MIN_CLEAN_HITS - 1)
    out = propose_purchase_category({"counterparty": history, "extraction": receipt(merchantCategory="restaurant")})
    assert out == answer("expense.travel.meals", "merchant_category")

  def test_a_cafe_with_a_personnel_cost_account_narrows_to_refreshments(self) -> None:
    out = propose_purchase_category({"suggestedAccount": "7690", "extraction": receipt(merchantCategory="cafe")})
    assert out == answer("expense.personnel.refreshments", "merchant_category")

  def test_a_restaurant_whose_counterparty_is_on_the_client_representation_account_is_stark(self) -> None:
    out = propose_purchase_category({"counterparty": booked("6072", 6), "extraction": receipt(merchantCategory="restaurant")})
    assert out == answer("expense.representation.client", "counterparty", "Stark")

  def test_falls_back_to_a_generic_word_in_the_supplier_name_when_extraction_gave_no_kind(self) -> None:
    out = propose_purchase_category({"extraction": receipt(supplierName="Taxi Stockholm AB")})
    assert out == answer("expense.travel.taxi", "merchant_category")
    out = propose_purchase_category({"extraction": receipt(merchantCategory="other", supplierName="Hotel Rival")})
    assert out == answer("expense.travel.hotel", "merchant_category")


class TestTheCountryPackIsAParameter:
  def test_reads_accounts_through_the_pack_it_is_given(self) -> None:
    pack = PurchaseCategoryAccountPack(
      country="XX", accounts_for=lambda _: (), categories_for=lambda account: ("expense.travel.flight",) if account == "X-100" else ()
    )
    out = propose_purchase_category({"counterparty": booked("X-100", 7)}, pack)
    assert out == answer("expense.travel.flight", "counterparty", "Stark")
    assert propose_purchase_category({"counterparty": booked("6212", 7)}, pack) is None


class TestCategoryOfLine:
  @pytest.mark.parametrize(
    ("text", "code"),
    [
      ("Mobilabonnemang Telia 5G", "expense.telecom.mobile"),
      ("Telia Mobilt bredband 4G", "expense.telecom.internet"),
      ("IT-support 3 h", "expense.software.services"),
      ("Datorsupport på plats", "expense.software.services"),
      ("Tåg Stockholm C - Göteborg C", "expense.travel.train"),
      ("Training course: Excel", "expense.education.training"),
      ("Lenovo ThinkPad computer", "expense.equipment.hardware"),
      ("Elastic Compute Cloud", "expense.software.cloud_hosting"),
      ("Adobe Creative Cloud subscription", "expense.software.saas"),
      ("Julbord 12 pers", "expense.representation.staff"),
      ("Personalrepresentation", "expense.representation.staff"),
      ("Representation kundmöte", "expense.representation.client"),
      ("Representation", "expense.representation.client"),
      ("Platsannons Blocket", "expense.personnel.recruitment"),
      ("Returfrakt", "expense.goods.freight"),
      ("Trängselskatt september", "expense.vehicle.congestion_tax"),
      ("Licensavgift musik", "expense.fees.royalties"),
      ("Registrar Registration Fee - example.org (1 yr)", "expense.software.domains"),
      ("Registrar Renewal Fee - example.io (1 yr)", "expense.software.domains"),
      ("Registreringsavgift varumärke", "expense.fees.authorities"),
      ("Registration fee", "expense.fees.authorities"),
      ("Registrar of Companies filing fee", "expense.fees.authorities"),
      ("Registrar Transfer Fee - example.com", "expense.software.domains"),
      ("Company registrar registration fee", "expense.fees.authorities"),
      ("Companies registrar filing fee", "expense.fees.authorities"),
      ("Filing fee paid to the Registrar", "expense.fees.authorities"),
      ("Registrar of Societies registration fee", "expense.fees.authorities"),
      ("Trademark registrar fee", "expense.fees.patents_trademarks"),
    ],
  )
  def test_names(self, text: str, code: str) -> None:
    assert category_of_line(text) == code

  @pytest.mark.parametrize(
    "text",
    [
      pytest.param("Serveringsavgift", id="a whole-word keyword does not fire inside another word"),
      # accounted#92: a compound is what its last part names; a gift is no client meal.
      pytest.param("Representationsgåva", id="representation opens the compound, it does not name it"),
      pytest.param("Price tag", id="diacritics are kept: tag is not tåg"),
      pytest.param("Advokat och revisor", id="two categories tie on equally specific words"),
      pytest.param("", id="an empty line"),
    ],
  )
  def test_is_undecided(self, text: str) -> None:
    assert category_of_line(text) is None


class TestDominantLineCategory:
  def test_needs_one_category_to_carry_the_dominant_share_of_the_line_value(self) -> None:
    assert LINE_DOMINANT_SHARE == 0.6
    assert dominant_line_category([line("Kontorsstol", 60), line("Okänd vara", 40)]) == "expense.equipment.furniture"
    assert dominant_line_category([line("Kontorsstol", 59), line("Okänd vara", 41)]) is None

  def test_answers_none_for_no_lines(self) -> None:
    assert dominant_line_category(None) is None
    assert dominant_line_category([]) is None


class TestMerchantKindOfSupplierName:
  def test_reads_one_generic_kind_word_and_refuses_two(self) -> None:
    assert merchant_kind_of_supplier_name("Restaurang Prinsen") == "restaurant"
    assert merchant_kind_of_supplier_name("Café Pascal") == "cafe"
    assert merchant_kind_of_supplier_name("Hotell & Restaurang Bryggan") is None
    assert merchant_kind_of_supplier_name("Clas Ohlson AB") is None
    assert merchant_kind_of_supplier_name(None) is None


class TestKeywords:
  def test_only_name_categories_of_the_taxonomy(self) -> None:
    assert set(PURCHASE_CATEGORY_KEYWORDS) <= set(PURCHASE_CATEGORY_CODES)

  def test_never_repeat_a_keyword_across_two_categories(self) -> None:
    owner: dict[str, str] = {}
    for code, keywords in PURCHASE_CATEGORY_KEYWORDS.items():
      for word in (*keywords.strong, *keywords.weak):
        key = word.removeprefix("=").lower()
        assert key not in owner, f'"{word}" in {code} and {owner[key]}'
        owner[key] = code


class TestASharedAccountAndTheDocumentAgreeingIsStark:
  SLACK = receipt(line("Slack Pro, monthly subscription (5 seats)", 437.5))

  def test_clean_history_on_5420_and_lines_that_say_subscription(self) -> None:
    out = propose_purchase_category({"counterparty": booked("5420", 12), "extraction": self.SLACK})
    assert out == answer("expense.software.saas", "counterparty", "Stark")

  def test_clean_history_on_5420_and_lines_that_say_licence(self) -> None:
    extraction = receipt(line("JetBrains perpetual license, 1 user", 2490))
    out = propose_purchase_category({"counterparty": booked("5420", 5), "extraction": extraction})
    assert out == answer("expense.software.licence", "counterparty", "Stark")

  def test_stays_trolig_while_the_history_is_thin(self) -> None:
    out = propose_purchase_category({"counterparty": booked("5420", STRONG_MIN_CLEAN_HITS - 1), "extraction": self.SLACK})
    assert out == answer("expense.software.saas", "lines")

  def test_stays_trolig_when_the_lines_name_a_category_the_account_does_not_hold(self) -> None:
    out = propose_purchase_category({"counterparty": booked("5420", 12), "extraction": receipt(line("Kontorsstol Markus", 1999))})
    assert out == answer("expense.equipment.furniture", "lines")

  def test_clean_history_on_kost_och_logi_and_a_hotel_receipt(self) -> None:
    out = propose_purchase_category({"counterparty": booked("5831", 6), "extraction": receipt(merchantCategory="hotel")})
    assert out == answer("expense.travel.hotel", "counterparty", "Stark")

  def test_clean_history_on_kost_och_logi_and_a_restaurant_receipt_a_meal_on_a_trip(self) -> None:
    out = propose_purchase_category({"counterparty": booked("5831", 4), "extraction": receipt(merchantCategory="restaurant")})
    assert out == answer("expense.travel.meals", "counterparty", "Stark")

  def test_clean_history_on_5810_and_a_taxi_slip(self) -> None:
    out = propose_purchase_category({"counterparty": booked("5810", 9), "extraction": receipt(merchantCategory="taxi")})
    assert out == answer("expense.travel.taxi", "counterparty", "Stark")

  def test_clean_personnel_cost_history_and_a_cafe_receipt_narrow_to_refreshments(self) -> None:
    out = propose_purchase_category({"counterparty": booked("7690", 7), "extraction": receipt(merchantCategory="cafe")})
    assert out == answer("expense.personnel.refreshments", "counterparty", "Stark")

  def test_outranks_a_suggested_account_that_only_says_trolig(self) -> None:
    out = propose_purchase_category({"counterparty": booked("5831", 6), "suggestedAccount": "6071", "extraction": receipt(merchantCategory="hotel")})
    assert out == answer("expense.travel.hotel", "counterparty", "Stark")

  def test_a_merchant_kind_that_shares_nothing_with_the_account_gives_no_answer(self) -> None:
    assert propose_purchase_category({"counterparty": booked("7690", 7), "extraction": receipt(merchantCategory="restaurant")}) is None

  def test_a_mixed_bag_on_a_shared_account_is_still_no_guess(self) -> None:
    assert propose_purchase_category({"counterparty": booked("5410", 30), "extraction": MIXED_BAG}) is None


class TestLineCategoryShares:
  def test_weighs_each_named_category_by_amount_the_undecided_lines_counted_in_the_whole(self) -> None:
    shares = line_category_shares([line("Kontorsstol", 300), line("Skruvdragare", 500), line("Okänd sak", 200)])
    assert shares == [("expense.equipment.tools", 0.5), ("expense.equipment.furniture", 0.3)]

  def test_counts_lines_when_the_document_has_no_amounts_and_keeps_line_order_on_a_tie(self) -> None:
    shares = line_category_shares([line("Kontorsstol"), line("Skruvdragare")])
    assert shares == [("expense.equipment.furniture", 0.5), ("expense.equipment.tools", 0.5)]

  def test_is_empty_without_lines(self) -> None:
    assert line_category_shares(None) == []
    assert line_category_shares([]) == []


class TestPurchaseCategoryAlternatives:
  def test_offers_what_a_restaurant_receipt_can_mean_where_the_proposal_stays_none(self) -> None:
    input_: PurchaseCategoryInput = {"extraction": receipt(merchantCategory="restaurant")}
    assert propose_purchase_category(input_) is None
    assert purchase_category_alternatives(input_) == [
      other("expense.representation.client", "merchant_category"),
      other("expense.representation.staff", "merchant_category"),
      other("expense.travel.meals", "merchant_category"),
    ]

  def test_offers_the_categories_of_a_shared_booked_account_at_most_the_limit(self) -> None:
    input_: PurchaseCategoryInput = {"counterparty": booked("5410", 9)}
    assert propose_purchase_category(input_) is None
    alternatives = purchase_category_alternatives(input_)
    assert len(alternatives) == MAX_PURCHASE_CATEGORY_ALTERNATIVES
    assert alternatives == [
      other("expense.equipment.hardware", "counterparty"),
      other("expense.equipment.furniture", "counterparty"),
      other("expense.equipment.tools", "counterparty"),
    ]
    assert len(purchase_category_alternatives(input_, limit=1)) == 1
    assert purchase_category_alternatives(input_, limit=0) == []

  def test_puts_a_category_two_sources_agree_on_first(self) -> None:
    # The chair carries 40 percent: too little to decide, enough to agree with the history.
    extraction = receipt(line("Kontorsstol", 400), line("Okänd sak", 600))
    input_: PurchaseCategoryInput = {"counterparty": booked("5410", 9), "extraction": extraction}
    assert propose_purchase_category(input_) is None
    codes = [a["code"] for a in purchase_category_alternatives(input_)]
    assert codes == ["expense.equipment.furniture", "expense.equipment.hardware", "expense.equipment.tools"]

  def test_puts_a_category_the_lines_name_alone_before_the_categories_of_a_shared_account(self) -> None:
    # A hardware store booked on 5410: the drill decides, the paint is the lines' own second word.
    extraction = receipt(line("Skruvdragare", 700), line("Färg", 300))
    input_: PurchaseCategoryInput = {"counterparty": booked("5410", 9), "extraction": extraction}
    assert propose_purchase_category(input_) == answer("expense.equipment.tools", "counterparty", "Stark")
    assert purchase_category_alternatives(input_) == [
      other("expense.goods.materials", "lines"),
      other("expense.equipment.hardware", "counterparty"),
      other("expense.equipment.furniture", "counterparty"),
    ]

  def test_offers_the_booked_history_when_the_lines_of_a_mixed_store_win_the_proposal(self) -> None:
    input_: PurchaseCategoryInput = {"counterparty": booked("6110", 20), "extraction": receipt(line("Skruvdragare", 1200))}
    assert propose_purchase_category(input_) == answer("expense.equipment.tools", "lines")
    assert purchase_category_alternatives(input_) == [other("expense.office.supplies", "counterparty")]

  def test_never_offers_the_proposal_itself_and_invents_nothing_when_the_evidence_names_one_category(self) -> None:
    input_: PurchaseCategoryInput = {"extraction": receipt(merchantCategory="taxi")}
    assert propose_purchase_category(input_) == answer("expense.travel.taxi", "merchant_category")
    assert purchase_category_alternatives(input_) == []
    assert purchase_category_alternatives({}) == []

  def test_offers_what_the_evidence_alone_proposes_under_a_persons_choice(self) -> None:
    input_: PurchaseCategoryInput = {"override": "expense.equipment.furniture", "counterparty": booked("6212", 12)}
    assert purchase_category_alternatives(input_) == [other("expense.telecom.mobile", "counterparty")]

  def test_offers_the_suppliers_instruction_first_when_a_choice_on_this_underlag_outranks_it(self) -> None:
    input_: PurchaseCategoryInput = {
      "override": "expense.equipment.furniture",
      "supplierInstruction": "expense.telecom.internet",
      "counterparty": booked("6212", 12),
    }
    assert purchase_category_alternatives(input_) == [
      other("expense.telecom.internet", "instruction"),
      other("expense.telecom.mobile", "counterparty"),
    ]

  def test_offers_the_history_under_the_suppliers_instruction(self) -> None:
    input_: PurchaseCategoryInput = {"supplierInstruction": "expense.telecom.internet", "counterparty": booked("6212", 12)}
    assert propose_purchase_category(input_) == answer("expense.telecom.internet", "instruction", "Ditt val")
    assert purchase_category_alternatives(input_) == [other("expense.telecom.mobile", "counterparty")]

  def test_offers_lines_only_from_the_alternative_share_of_the_document(self) -> None:
    def shipping(share: float) -> PurchaseCategoryInput:
      return {"extraction": receipt(line("Frakt", share * 1000), line("Okänd sak", (1 - share) * 1000))}

    assert purchase_category_alternatives(shipping(0.05)) == []
    assert purchase_category_alternatives(shipping(LINE_ALTERNATIVE_SHARE)) == [other("expense.goods.freight", "lines")]

  def test_offers_only_a_persons_instruction_on_a_document_that_is_not_a_purchase(self) -> None:
    letter: PurchaseCategoryExtraction = {"documentKind": "government_letter", "merchantCategory": "restaurant"}
    input_: PurchaseCategoryInput = {"override": "expense.fees.authorities", "supplierInstruction": "expense.fees.memberships", "extraction": letter}
    assert purchase_category_alternatives(input_) == [other("expense.fees.memberships", "instruction")]
    assert purchase_category_alternatives({"extraction": letter}) == []
