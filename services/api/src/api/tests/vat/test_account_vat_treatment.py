"""src/lib/vat/__tests__/account-vat-treatment.test.ts."""

from typing import Any

import pytest
from api.accounts.bas_data.class_4_purchases import CLASS_4_ACCOUNTS
from api.reports.vat_revenue_accounts import infer_domestic_sales_rate
from api.vat.account_vat_treatment import (
  NOT_DOMESTIC_SALE,
  default_rate_for_vat_treatment,
  is_vat_treatment_allowed_for_account_class,
  resolve_vat_treatment_ruta,
  suggest_vat_treatment,
  vat_rate_from_label,
  vat_treatments_for_account_class,
)

VETOED_LABELS = [
  "Försäljning undantag 25 % moms",
  "Försäljning momsbefriad 25 % moms",
  "Försäljning ej moms 25 % moms",
  "Försäljning eu-land 25 % moms",
  "Försäljning momsfri 25 % moms",
  "Försäljning export 25 % moms",
  "Försäljning 0 % 25 % moms",
  "FÖRSÄLJNING UNDANTAG 25 % MOMS",
]


def _suggested(treatment: str, rate: float | None) -> dict[str, Any]:
  return {"treatment": treatment, "rate": rate}


def _ruta(box: str, side: str) -> dict[str, str]:
  return {"box": box, "side": side}


class TestALabelThatSaysAClass3AccountIsNoDomesticTaxableSale:
  """One veto: the import suggestion and the declaration's inference used to hold a list each, and each missed words the other
  had. The inference's half waits for reports.api.09."""

  @pytest.mark.parametrize("label", VETOED_LABELS)
  def test_vetoes_the_rate_on_the_suggestion_door(self, label: str) -> None:
    assert NOT_DOMESTIC_SALE.search(label)
    assert (suggest_vat_treatment("3041", label) or {}).get("treatment") != "standard_25"

  @pytest.mark.needs_stub("api.reports.vat_revenue_accounts.infer_domestic_sales_rate")
  @pytest.mark.parametrize("label", VETOED_LABELS)
  def test_vetoes_the_rate_on_the_declaration_door(self, label: str) -> None:
    assert infer_domestic_sales_rate("3041", label) is None

  def test_a_plain_taxable_label_keeps_its_rate_on_the_suggestion_door(self) -> None:
    assert suggest_vat_treatment("3041", "Försäljning tjänster 25 % moms") == _suggested("standard_25", 0.25)

  @pytest.mark.needs_stub("api.reports.vat_revenue_accounts.infer_domestic_sales_rate")
  def test_a_plain_taxable_label_keeps_its_rate_on_the_declaration_door(self) -> None:
    assert infer_domestic_sales_rate("3041", "Försäljning tjänster 25 % moms") == 0.25

  def test_a_decimal_that_ends_in_0_percent_is_no_zero_rate(self) -> None:
    assert not NOT_DOMESTIC_SALE.search("Försäljning 1,0 % avgift 25 % moms")


class TestResolveVatTreatmentRuta:
  def test_maps_revenue_treatments_to_their_momsdeklaration_boxes(self) -> None:
    boxes = {
      "standard_25": "ruta05",
      "reverse_charge_domestic": "ruta41",
      "reverse_charge_eu_goods": "ruta35",
      "reverse_charge_eu_services": "ruta39",
      "export_goods": "ruta36",
      "export_services": "ruta40",
      "exempt": "ruta42",
      "vmb": "ruta07",
      "rental_voluntary": "ruta08",
    }
    assert {t: resolve_vat_treatment_ruta(t, 3) for t in boxes} == {t: _ruta(box, "credit") for t, box in boxes.items()}

  def test_maps_purchase_treatments_by_purchase_class(self) -> None:
    assert resolve_vat_treatment_ruta("reverse_charge_eu_goods", 4) == _ruta("ruta20", "debit")
    assert resolve_vat_treatment_ruta("reverse_charge_eu_services", 4) == _ruta("ruta21", "debit")
    assert resolve_vat_treatment_ruta("reverse_charge_non_eu_services", 5) == _ruta("ruta22", "debit")
    assert resolve_vat_treatment_ruta("reverse_charge_domestic", 4) == _ruta("ruta23", "debit")
    assert resolve_vat_treatment_ruta("reverse_charge_domestic", 4, "4425") == _ruta("ruta24", "debit")
    assert resolve_vat_treatment_ruta("reverse_charge_domestic", 5) == _ruta("ruta24", "debit")
    assert resolve_vat_treatment_ruta("export_goods", 4) is None
    assert resolve_vat_treatment_ruta("exempt", 4) is None

  def test_keeps_oss_revenue_off_the_declaration_and_offers_it_only_for_revenue_accounts(self) -> None:
    # Unionsordningen: declared in the OSS declaration, never in a ruta.
    assert resolve_vat_treatment_ruta("oss", 3) is None
    assert resolve_vat_treatment_ruta("oss", 4) is None
    assert "oss" in vat_treatments_for_account_class(3)
    assert "reverse_charge_non_eu_services" not in vat_treatments_for_account_class(3)
    assert "oss" not in vat_treatments_for_account_class(4)
    assert default_rate_for_vat_treatment("oss", 3) is None


# BAS 2026 names what each account buys, and that decides the ruta: råvaror och material file ruta 23, tjänster file ruta 24.
# Read from the repo's BAS data rather than a hand-kept list, so a renamed or added group 44 account is checked too. 4400 is
# the group account for both and is left out.
GROUP_44 = [a for a in CLASS_4_ACCOUNTS if a["account_group"] == "44" and a["account_number"] != "4400"]


class TestOmvandBetalningsskyldighetInomSverigeOnTheBasGroup44Accounts:
  """crm#1754."""

  def test_covers_the_varor_and_tjanster_accounts_with_and_without_a_stated_sats(self) -> None:
    assert [a["account_number"] for a in GROUP_44] == ["4410", "4415", "4416", "4417", "4420", "4425", "4426", "4427"]

  @pytest.mark.parametrize(("account", "name"), [(a["account_number"], a["account_name"]) for a in GROUP_44])
  def test_files_the_ruta_its_bas_name_gives(self, account: str, name: str) -> None:
    box = "ruta24" if "tjänster" in name else "ruta23"
    assert resolve_vat_treatment_ruta("reverse_charge_domestic", 4, account) == _ruta(box, "debit")

  def test_files_4420_in_ruta_24_where_its_sie_label_suggestion_now_lands_too(self) -> None:
    assert resolve_vat_treatment_ruta("reverse_charge_domestic", 4, "4420") == _ruta("ruta24", "debit")
    suggested = suggest_vat_treatment("4420", "Inköp av tjänster i Sverige, omvänd betalningsskyldighet")
    assert suggested == _suggested("reverse_charge_domestic", 0.25)
    assert resolve_vat_treatment_ruta(suggested["treatment"], 4, "4420") == _ruta("ruta24", "debit")

  def test_leaves_the_group_account_and_numbers_outside_bas_on_the_varor_default(self) -> None:
    for account in ("4400", "4421", "4428", "4429"):
      assert resolve_vat_treatment_ruta("reverse_charge_domestic", 4, account) == _ruta("ruta23", "debit")


class TestMomsfriaEuInkop:
  def test_declines_a_momsfri_eu_purchase_rather_than_inventing_a_reverse_charge(self) -> None:
    # BAS 4518 exists beside 4515 to 4517 and is deliberately absent from ACCOUNT_RUTA: an exempt acquisition is not
    # self-assessed, so there is nothing to declare. Without the rule the label reads EU and varor, answers reverse charge, and
    # defaults to 25 % because the name states no percentage.
    assert suggest_vat_treatment("4059", "Inköp varor EG momsfri") is None
    assert suggest_vat_treatment("4518", "Inköp av råvaror och material från annat EU-land momsfri") is None

  def test_still_reads_the_taxable_eu_purchases_beside_it(self) -> None:
    assert suggest_vat_treatment("4056", "Inköp varor 25% EG") == _suggested("reverse_charge_eu_goods", 0.25)
    assert suggest_vat_treatment("4057", "Inköp varor 12% EG") == _suggested("reverse_charge_eu_goods", 0.12)

  def test_leaves_the_sales_side_alone_where_momsfri_eu_goods_are_ruta_35(self) -> None:
    # A momsfri supply is a zero-rated intra-EU supply and belongs in ruta 35; a momsfri acquisition belongs nowhere.
    assert suggest_vat_treatment("3058", "Försäljn varor EG momsfri") == _suggested("reverse_charge_eu_goods", 0)


class TestTrepartshandel:
  def test_files_the_middleman_on_both_sides_of_the_trade(self) -> None:
    assert resolve_vat_treatment_ruta("triangulation_eu_goods", 3) == _ruta("ruta38", "credit")
    assert resolve_vat_treatment_ruta("triangulation_eu_goods", 4) == _ruta("ruta37", "debit")

  def test_carries_no_rate_on_either_side_purchases_included(self) -> None:
    # The fall-through for reverse charge answers 0.25 on classes 4 to 6, and a middleman does not self-assess acquisition VAT
    # at all: the tax is accounted for by the final buyer in the destination country.
    assert [default_rate_for_vat_treatment("triangulation_eu_goods", c) for c in (3, 4, 5)] == [0, 0, 0]

  def test_reads_a_treparts_label_without_taking_the_rate_the_name_states(self) -> None:
    # The percentage is a goods category in that naming scheme, not a sats, and the trade carries neither.
    assert suggest_vat_treatment("3057", "Treparts försäljn varor till EG 25%") == _suggested("triangulation_eu_goods", 0)
    assert suggest_vat_treatment("4055", "Trepartsförv varor fr EG") == _suggested("triangulation_eu_goods", 0)


class TestMomspliktigaUttagOchImportunderlag:
  def test_files_each_on_its_own_box_by_account_class(self) -> None:
    assert resolve_vat_treatment_ruta("own_use", 3) == _ruta("ruta06", "credit")
    assert resolve_vat_treatment_ruta("import_goods", 4) == _ruta("ruta50", "debit")

  def test_refuses_each_on_the_other_side_of_the_ledger(self) -> None:
    assert resolve_vat_treatment_ruta("own_use", 4) is None
    assert is_vat_treatment_allowed_for_account_class("import_goods", 3) is False
    assert is_vat_treatment_allowed_for_account_class("own_use", 3) is True
    assert is_vat_treatment_allowed_for_account_class("import_goods", 4) is True

  def test_starts_at_25_percent_because_the_box_covers_three_rates(self) -> None:
    assert default_rate_for_vat_treatment("own_use", 3) == 0.25
    assert default_rate_for_vat_treatment("import_goods", 4) == 0.25

  def test_reads_an_uttag_label_and_the_rate_it_names(self) -> None:
    assert suggest_vat_treatment("3401", "Försäljning/uttag av varor 25 %") == _suggested("own_use", 0.25)
    assert suggest_vat_treatment("3910", "Egna uttag av tjänster 12 %") == _suggested("own_use", 0.12)

  def test_keeps_momsfria_uttag_in_ruta_42_where_bas_3404_puts_them(self) -> None:
    # The uttag rule sits after the momsfri rule on purpose: an exempt withdrawal does not belong in ruta 06.
    assert suggest_vat_treatment("3404", "Momsfria uttag") == _suggested("exempt", 0)

  def test_never_reads_a_motkonto_as_the_basis_it_counters(self) -> None:
    # "Motkonto beskattningsunderlag import" took import_goods from the rule meant for 4545, so the counter-account would have
    # joined ruta 50 on the debit side and subtracted its own credit from the box the basis was filling.
    assert suggest_vat_treatment("4549", "Motkonto beskattningsunderlag import") is None
    assert suggest_vat_treatment("4598", "Motkonto beräknad omvänd moms") is None
    # The account it counters still reads as the basis.
    assert suggest_vat_treatment("4545", "Beskattningsunderlag vid import 25 %") == _suggested("import_goods", 0.25)

  def test_reads_an_import_basis_label_but_still_declines_a_plain_import_cost_account(self) -> None:
    # Ruta 50 is tullvärde plus tullar plus bikostnader, booked on its own account; an account that merely buys imported goods
    # holds what the supplier invoiced, and routing that to ruta 50 would overstate the basis.
    assert suggest_vat_treatment("4540", "Beskattningsunderlag vid import 25 %") == _suggested("import_goods", 0.25)
    assert suggest_vat_treatment("4049", "Inköp varor import") is None


class TestSuggestVatTreatment:
  def test_suggests_the_issue_examples_from_labels_not_sie_metadata(self) -> None:
    assert suggest_vat_treatment("3041", "Försäljning tjänst 25% sv") == _suggested("standard_25", 0.25)
    assert suggest_vat_treatment("4056", "Inköp varor 25% EU") == _suggested("reverse_charge_eu_goods", 0.25)

  def test_does_not_guess_from_an_account_number_alone(self) -> None:
    assert suggest_vat_treatment("3041", "Projektintäkt") is None
    assert suggest_vat_treatment("4056", "Projektkostnad") is None

  def test_does_not_suggest_an_unsupported_purchase_treatment_for_imports_of_goods(self) -> None:
    assert suggest_vat_treatment("4545", "Import varor utanför EU 25%") is None

  def test_checks_outside_eu_labels_before_the_generic_eu_matcher(self) -> None:
    assert suggest_vat_treatment("3048", "Export tjänster utanför EU") == _suggested("export_services", 0)
    assert suggest_vat_treatment("3108", "Försäljning varor till annat EU-land, momsfri") == _suggested("reverse_charge_eu_goods", 0)
    assert suggest_vat_treatment("6545", "Inköp tjänster utanför EU 25%") == _suggested("reverse_charge_non_eu_services", 0.25)

  def test_recognises_oss_labels_and_leaves_momspliktig_eu_forsaljning_for_review(self) -> None:
    # Fortnox has no OSS accounts in its base chart; users name their own per country and rate.
    assert suggest_vat_treatment("3111", "Försäljning enl. OSS (Spanien 21%)") == _suggested("oss", None)
    assert suggest_vat_treatment("3112", "Försäljning varor unionsordningen Tyskland") == _suggested("oss", None)
    # BAS 3106 is Swedish moms below the OSS threshold or OSS above it; a ruta 35 suggestion is wrong either way.
    assert suggest_vat_treatment("3106", "Försäljning varor till annat EU-land, momspliktig") is None

  def test_does_not_match_eu_inside_an_unrelated_word(self) -> None:
    assert suggest_vat_treatment("4010", "Reumatologiska varor") is None

  def test_reads_eg_labels_as_the_union_exactly_like_their_eu_spelling(self) -> None:
    # "EG" (Europeiska gemenskapen) is the pre-Lisbon name for the union, and one chart carries both spellings.
    assert suggest_vat_treatment("3048", "Försäljn tjänst EG momsfri") == _suggested("reverse_charge_eu_services", 0)
    assert suggest_vat_treatment("3058", "Försäljn varor EG momsfri") == _suggested("reverse_charge_eu_goods", 0)
    assert suggest_vat_treatment("4056", "Inköp varor 25% EG") == _suggested("reverse_charge_eu_goods", 0.25)
    assert suggest_vat_treatment("4058", "Inköp varor EG 6%") == _suggested("reverse_charge_eu_goods", 0.06)

  def test_checks_outside_eg_labels_before_the_generic_union_matcher(self) -> None:
    assert suggest_vat_treatment("3045", "Försäljn tjänst utanför EG momsfri") == _suggested("export_services", 0)
    assert suggest_vat_treatment("3055", "Försäljn varor utanför EG momsfri") == _suggested("export_goods", 0)
    # An import has no supported purchase treatment: the EG spelling must not fall through to the intra-union goods branch.
    assert suggest_vat_treatment("4545", "Import varor utanför EG 25%") is None

  def test_does_not_match_eg_inside_an_unrelated_word_or_a_wider_place_name(self) -> None:
    assert suggest_vat_treatment("4010", "Egna uttag av varor") is None
    assert suggest_vat_treatment("5410", "Förbrukningsinventarier, regionala") is None
    # "utanför Europa" is not "utanför EU": without the word boundary this read as an export and zero-rated the row.
    assert suggest_vat_treatment("3055", "Försäljning varor utanför Europa") is None

  def test_keeps_vmb_without_a_generic_booking_rate(self) -> None:
    assert suggest_vat_treatment("3211", "Försäljning VMB") == _suggested("vmb", None)
    assert default_rate_for_vat_treatment("vmb", 3) is None


class TestANegatedUnionNameReadsAsOutsideTheUnion:
  """crm#1146: a custom account named "... (ej EU)" missed the outside-union matcher, hit the union matcher on the bare word and
  was suggested as an EU reverse charge (ruta 21) when the label says the opposite (ruta 22)."""

  @pytest.mark.parametrize(
    ("account", "name"),
    [
      ("6541", "IT-tjänster utlandet (ej EU)"),
      ("6542", "Inköp tjänster ej EU"),
      ("6543", "Inköp tjänster inte EU"),
      ("6544", "Inköp tjänster icke EU"),
      ("6545", "Inköp tjänster icke-EU"),
      ("6546", "Inköp tjänster utom EU"),
      ("6547", "Inköp tjänster exkl EU"),
      ("6548", "Inköp tjänster exkl. EU"),
      ("6549", "Inköp tjänster exklusive EU"),
      ("4531", "Inköp tjänster non-EU"),
      ("4532", "Inköp tjänster (ej EG)"),
      ("4533", "Inköp tjänster icke-EG"),
      ("5611", "Tjänster utlandet, EJ EU-land"),
    ],
  )
  def test_purchase_of_services_is_ruta_22_not_ruta_21(self, account: str, name: str) -> None:
    assert suggest_vat_treatment(account, name) == _suggested("reverse_charge_non_eu_services", 0.25)

  def test_still_takes_the_rate_the_label_names(self) -> None:
    assert suggest_vat_treatment("6541", "IT-tjänster utlandet (ej EU) 12%") == _suggested("reverse_charge_non_eu_services", 0.12)

  @pytest.mark.parametrize(
    ("account", "name"),
    [
      ("4541", "Inköp varor utlandet (ej EU)"),
      ("4542", "Inköp varor icke-EU 25%"),
      ("4543", "Inköp varor exkl. EG"),
      ("4544", "Inköp varor utom EU"),
    ],
  )
  def test_purchase_of_goods_is_not_an_eu_acquisition(self, account: str, name: str) -> None:
    assert suggest_vat_treatment(account, name) is None

  @pytest.mark.parametrize(
    ("account", "name", "treatment"),
    [
      ("3055", "Försäljning varor (ej EU)", "export_goods"),
      ("3056", "Försäljn varor icke-EG momsfri", "export_goods"),
      ("3057", "Försäljning varor utom EU", "export_goods"),
      ("3045", "Försäljning tjänster ej EU", "export_services"),
      ("3046", "Försäljn tjänst exkl. EG momsfri", "export_services"),
      ("3047", "Försäljning tjänster inte EU 25%", "export_services"),
    ],
  )
  def test_sale_is_an_export_not_an_eu_supply(self, account: str, name: str, treatment: str) -> None:
    assert suggest_vat_treatment(account, name) == _suggested(treatment, 0)

  # The negation has to sit directly in front of the union word. Every label here carries both a negation and the union name,
  # and none of them says the trade is outside the union.
  @pytest.mark.parametrize(
    ("account", "name", "treatment"),
    [
      ("6540", "IT-tjänster EU, ej avdragsgill moms", "reverse_charge_eu_services"),
      ("4535", "Ej avdragsgill moms, inköp tjänster EU", "reverse_charge_eu_services"),
      ("4536", "Inköp tjänster EU (ej Sverige)", "reverse_charge_eu_services"),
      ("4537", "Inköp tjänster inom EU, inte Norge", "reverse_charge_eu_services"),
      ("4515", "Inköp varor EU exkl moms", "reverse_charge_eu_goods"),
      ("4516", "Inköp varor exkl. frakt EU", "reverse_charge_eu_goods"),
      ("4517", "Inköp varor Canon EU", "reverse_charge_eu_goods"),
      # The moms is what is excluded here, not the union.
      ("4538", "Inköp tjänster exkl. EU-moms", "reverse_charge_eu_services"),
      ("4539", "Inköp tjänster ej EU-moms", "reverse_charge_eu_services"),
    ],
  )
  def test_purchase_stays_inside_the_union(self, account: str, name: str, treatment: str) -> None:
    assert suggest_vat_treatment(account, name) == _suggested(treatment, 0.25)

  @pytest.mark.parametrize(
    ("account", "name", "treatment"),
    [
      ("3308", "Försäljning tjänster EU, ej momspliktig", "reverse_charge_eu_services"),
      ("3108", "Försäljning varor EU exkl frakt", "reverse_charge_eu_goods"),
    ],
  )
  def test_sale_stays_inside_the_union(self, account: str, name: str, treatment: str) -> None:
    assert suggest_vat_treatment(account, name) == _suggested(treatment, 0)

  def test_does_not_read_a_negated_wider_place_name_as_outside_the_union(self) -> None:
    assert suggest_vat_treatment("3055", "Försäljning varor (ej Europa)") is None
    assert suggest_vat_treatment("6541", "Inköp tjänster icke-europeiska") is None


class TestALabelThatNamesASwedishSats:
  def test_reads_a_fee_account_with_a_rate_as_a_domestic_sale_at_that_rate(self) -> None:
    # Company-numbered 35xx accounts: in no static ruta map, so without a suggestion the basis reached no ruta while the moms
    # still did.
    assert suggest_vat_treatment("3543", "Faktureringavgift 12%") == _suggested("reduced_12", 0.12)
    assert suggest_vat_treatment("3544", "Faktureringavgift 6%") == _suggested("reduced_6", 0.06)
    assert suggest_vat_treatment("3545", "Fakturerade frakter 25 %") == _suggested("standard_25", 0.25)

  def test_keeps_reading_a_sales_label_with_a_spaced_rate(self) -> None:
    assert suggest_vat_treatment("3002", "Försäljning 12 %") == _suggested("reduced_12", 0.12)

  def test_accepts_procent_and_a_trailing_moms(self) -> None:
    assert suggest_vat_treatment("3590", "Övriga intäkter 25 procent moms") == _suggested("standard_25", 0.25)
    assert suggest_vat_treatment("3591", "Serviceavgift 6% moms") == _suggested("reduced_6", 0.06)

  def test_lets_the_exempt_export_and_reverse_charge_rules_win_over_the_percentage(self) -> None:
    assert suggest_vat_treatment("3004", "Momsfri försäljning 25%") == _suggested("exempt", 0)
    assert suggest_vat_treatment("3305", "Försäljning tjänster export 25%") == _suggested("export_services", 0)
    assert suggest_vat_treatment("3231", "Försäljning omvänd moms 25%") == _suggested("reverse_charge_domestic", 0)

  def test_leaves_a_rate_label_with_an_unresolved_non_domestic_marker_for_review(self) -> None:
    assert suggest_vat_treatment("3541", "Faktureringsavgift EU 25%") is None
    assert suggest_vat_treatment("3542", "Faktureringsavgift export 25%") is None
    assert suggest_vat_treatment("3549", "Faktureringsavgift 0% / 25%") is None

  def test_leaves_a_rate_label_with_an_exempt_wording_other_than_momsfri_for_review(self) -> None:
    assert suggest_vat_treatment("3009", "Försäljning undantagen moms 25%") is None
    assert suggest_vat_treatment("3990", "Övr intäkter ej momspliktiga 25%") is None
    assert suggest_vat_treatment("3991", "Intäkter ej moms 12%") is None
    assert suggest_vat_treatment("3992", "Momsbefriad försäljning 6%") is None

  def test_does_not_suggest_ruta_05_for_premises_rental_with_a_rate_but_no_frivillig_marker(self) -> None:
    # Premises rental carries moms only under frivillig skattskyldighet, which is ruta 08.
    assert suggest_vat_treatment("3911", "Hyra lokal 25%") is None
    assert suggest_vat_treatment("3912", "Uthyrning lokaler 25%") is None
    assert suggest_vat_treatment("3913", "Frivillig uthyrning lokal 25%") == _suggested("rental_voluntary", 0.25)
    # Renting out equipment is an ordinary taxable supply.
    assert suggest_vat_treatment("3914", "Uthyrning maskiner 25%") == _suggested("standard_25", 0.25)

  def test_does_not_guess_a_purchase_treatment_from_a_rate_alone(self) -> None:
    # A domestic purchase has no base ruta, and its moms reaches ruta 48 via 2641.
    assert suggest_vat_treatment("4010", "Inköp varor 12%") is None
    assert suggest_vat_treatment("5460", "Förbrukningsmaterial 25 %") is None


class TestVatRateFromLabel:
  def test_reads_one_sats_in_any_common_spelling(self) -> None:
    assert vat_rate_from_label("Faktureringavgift 12%") == 0.12
    assert vat_rate_from_label("Försäljning 6 % moms") == 0.06
    assert vat_rate_from_label("Intäkter 25 Procent") == 0.25

  def test_names_no_sats_for_a_decimal_two_rates_or_none(self) -> None:
    labels = ("Ränta 0,6 %", "Provision 1.25%", "Livsmedel 12% och övrigt 25%", "Faktureringsavgifter", "Försäljning 16%")
    assert [vat_rate_from_label(label) for label in labels] == [None] * 5
