"""The source system's momskod on the mappings of an SIE import: the server's part of
src/lib/import/__tests__/account-vat-treatment.test.ts. What the mapping step then makes of a row is the web's:
apps/web/src/lib/import/account-vat-treatment.test.ts."""

from datetime import date
from typing import Any

import pytest
from api.accounts.bas_reference import BAS_REFERENCE
from api.migration_providers.fortnox_vat_codes import fortnox_vat_code_to_treatment
from api.sie.account_mapper import suggest_mappings
from api.sie.account_sync import build_sie_vat_defaults
from api.sie.account_vat_treatment import apply_source_vat_codes
from api.sie.rc_basis_pairs import rc_basis_pairs_by_account

MARCH, JUNE = 1772323200000, 1780272000000
WITHOUT_MOMSKOD = {"defaultVatTreatment": None, "vatTreatmentSuggested": False, "vatTreatmentReviewed": False, "requiresVatTreatmentReview": True}


def _mapping(account: str, name: str, **over: Any) -> dict[str, Any]:
  row = {"sourceAccount": account, "sourceName": name, "targetAccount": account, "targetName": name}
  return {**row, "confidence": 1, "matchType": "exact", "isOverride": False, **over}


def _beside(account: str, name: str, *, latest: bool = True, pair: tuple[str, str] = ("4535", "4599"), **over: Any) -> dict[str, Any]:
  """A cost account 8 vouchers book beside a pair, the file ending on the pair unless told otherwise."""
  evidence: dict[str, Any] = {"pairs": [{"legs": [pair[0]], "offsets": [pair[1]], "vouchers": 8, "lastAt": MARCH}]}
  return _mapping(account, name, rcBasisPair=evidence if latest else {**evidence, "ownBasisLastAt": JUNE}, **over)


def _coded(rows: list[dict[str, Any]], **codes: str) -> list[dict[str, Any]]:
  return apply_source_vat_codes(rows, {key.removeprefix("_"): code for key, code in codes.items()}, fortnox_vat_code_to_treatment)


class TestApplySourceVatCodes:
  def test_prefills_a_translated_code_as_a_suggestion_that_still_needs_the_confirm(self) -> None:
    sales, purchase = _coded([_mapping("3041", "Försäljn tjänst 25% sv"), _mapping("4056", "Inköp varor EU")], _3041=" MP1 ", _4056="IVEU")
    suggested = {"vatTreatmentSuggested": True, "vatTreatmentReviewed": False, "requiresVatTreatmentReview": True, "defaultVatRate": 0.25}
    assert sales == {**_mapping("3041", "Försäljn tjänst 25% sv"), **suggested} | {
      "providerVatCode": "MP1",
      "providerVatTreatment": "standard_25",
      "defaultVatTreatment": "standard_25",
    }
    assert purchase == {**_mapping("4056", "Inköp varor EU"), **suggested} | {
      "providerVatCode": "IVEU",
      "providerVatTreatment": "reverse_charge_eu_goods",
      "defaultVatTreatment": "reverse_charge_eu_goods",
    }

  def test_takes_the_acquisition_rate_from_the_label_on_a_reverse_charge_purchase_account(self) -> None:
    name = "Inköp av varor från annat EU-land"
    rows = [_mapping("4516", f"{name}, 12%"), _mapping("4517", f"{name}, 6%"), _mapping("4515", name)]
    assert [row["defaultVatRate"] for row in _coded(rows, _4516="IVEU", _4517="IVEU", _4515="IVEU")] == [0.12, 0.06, 0.25]

  def test_keeps_an_untranslated_code_visible_without_deciding_the_treatment(self) -> None:
    [row] = _coded([_mapping("3001", "Uttag")], _3001="UT")
    assert row == {**_mapping("3001", "Uttag"), "providerVatCode": "UT", "providerVatTreatment": None}

  def test_leaves_remapped_accounts_other_classes_and_accounts_without_a_code_alone(self) -> None:
    rows = [
      _mapping("1930", "Bank"),
      _mapping("2611", "Utgående moms"),
      _mapping("3041", "Försäljning"),
      _mapping("3041", "Försäljning", targetAccount="3010", targetName="Försäljning"),
    ]
    assert all(after is before for before, after in zip(rows, _coded(rows, _1930="MP1", _2611="U1", _3010="MP1"), strict=True))

  @pytest.mark.parametrize("own", [None, "exempt"])
  def test_never_touches_a_row_the_user_answered(self, own: str | None) -> None:
    answered = _mapping("3041", "Försäljning", defaultVatTreatment=own, vatTreatmentReviewed=True, requiresVatTreatmentReview=True)
    assert _coded([answered], _3041="MP1")[0] is answered

  def test_reopens_a_row_the_chart_settled_only_where_the_code_names_another_treatment(self) -> None:
    settled = {"defaultVatTreatment": "standard_25", "defaultVatRate": 0.25, "vatTreatmentReviewed": True, "requiresVatTreatmentReview": False}
    row = _mapping("3041", "Försäljning", **settled)
    [agrees], [differs] = _coded([row], _3041="MP1"), _coded([row], _3041="MF")
    assert agrees == {**row, "providerVatCode": "MP1", "providerVatTreatment": "standard_25"}
    assert (differs["defaultVatTreatment"], differs["defaultVatRate"]) == ("exempt", 0)
    assert (differs["vatTreatmentReviewed"], differs["requiresVatTreatmentReview"]) == (False, True)


class TestABasisTheFileBooksOnASeparatePair:
  """crm#1096."""

  def test_does_not_prefill_a_reverse_charge_code_on_a_cost_account_the_file_ends_up_booking_beside_a_pair(self) -> None:
    [row] = _coded([_beside("5420", "Programvaror")], _5420="ITEU")
    assert row.items() >= {"providerVatCode": "ITEU", "providerVatTreatment": "reverse_charge_eu_services", **WITHOUT_MOMSKOD, "defaultVatRate": None}.items()

  def test_keeps_the_code_where_the_file_ends_on_the_account_carrying_its_own_basis(self) -> None:
    [row] = _coded([_beside("5420", "Programvaror", latest=False)], _5420="ITEU")
    assert (row["defaultVatTreatment"], row["vatTreatmentSuggested"], row["requiresVatTreatmentReview"]) == ("reverse_charge_eu_services", True, True)

  def test_keeps_the_momskod_where_the_leg_beside_the_account_reports_nowhere(self) -> None:
    rows = [_beside("6540", "IT-tjänster", pair=("4500", "4598")), _mapping("4500", "Övriga momsrelaterade inköp")]
    assert _coded(rows, _6540="ITEU")[0]["defaultVatTreatment"] == "reverse_charge_eu_services"

  def test_rules_the_momskod_out_beside_a_leg_of_the_charts_own_that_gets_one_itself(self) -> None:
    rows = [_beside("5460", "Inköp varor EU", pair=("4505", "4599")), _mapping("4505", "Underlag")]
    by_code = _coded(rows, _5460="IVEU", _4505="IVEU")[0]
    assert by_code.items() >= {"providerVatTreatment": "reverse_charge_eu_goods", **WITHOUT_MOMSKOD}.items()
    by_row = _coded([rows[0], rows[1] | {"defaultVatTreatment": "reverse_charge_eu_goods"}], _5460="IVEU")[0]
    assert by_row["defaultVatTreatment"] is None
    # A leg with no momskod reports nothing, so the cost account's stays; so does one the file carries to another account.
    assert _coded(rows, _5460="IVEU")[0]["defaultVatTreatment"] == "reverse_charge_eu_goods"
    moved = _coded([rows[0], rows[1] | {"targetAccount": "4535"}], _5460="IVEU")[0]
    assert moved["defaultVatTreatment"] is None

  def test_leaves_a_momskod_the_chart_has_in_place_where_the_vouchers_rule_the_code_out(self) -> None:
    settled = {"defaultVatTreatment": "reverse_charge_eu_services", "defaultVatRate": 0.25, "vatTreatmentReviewed": True, "requiresVatTreatmentReview": False}
    row = _beside("5420", "Programvaror", **settled)
    assert _coded([row], _5420="ITGLOB") == [{**row, "providerVatCode": "ITGLOB", "providerVatTreatment": "reverse_charge_non_eu_services"}]
    assert build_sie_vat_defaults([row]) == {"5420": {"treatment": "reverse_charge_eu_services", "rate": 0.25}}

  def test_from_vouchers_to_chart(self) -> None:
    def voucher(day: int, *lines: tuple[str, int]) -> dict[str, Any]:
      return {"date": date(2026, 2, day), "lines": [{"account": account, "amount": amount} for account, amount in lines]}

    vouchers = [
      voucher(1, ("1930", -100), ("5420", 100), ("4535", 100), ("4599", -100), ("2645", 25), ("2614", -25)),
      voucher(5, ("1930", -200), ("6540", 200), ("2645", 50), ("2614", -50)),
      # The pair's leg is the group account 4500: only the momskod reports ruta 21.
      voucher(10, ("1930", -1000), ("6550", 1000), ("4500", 1000), ("4598", -1000), ("2645", 250), ("2614", -250)),
    ]
    names = {"4500": "Övriga momsrelaterade inköp", "4535": "Inköp tjänster EU 25%", "4599": "Justering omvänd moms"}
    names |= {"5420": "Programvaror", "6540": "IT-tjänster", "6550": "Konsultarvoden"}
    pairs = rc_basis_pairs_by_account(vouchers)
    mappings = [
      row | ({"rcBasisPair": pairs[row["sourceAccount"]]} if row["sourceAccount"] in pairs else {})
      for row in suggest_mappings([{"number": number, "name": name} for number, name in names.items()], list(BAS_REFERENCE))
    ]
    # "Bekräfta alla föreslagna", then what the import writes onto the chart.
    confirmed = [row | {"vatTreatmentReviewed": True} for row in _coded(mappings, _5420="ITEU", _6540="ITGLOB", _6550="ITEU")]
    defaults = build_sie_vat_defaults(confirmed)
    assert defaults["5420"] == {"treatment": None, "rate": None}
    assert defaults["6540"] == {"treatment": "reverse_charge_non_eu_services", "rate": 0.25}
    assert defaults["6550"] == {"treatment": "reverse_charge_eu_services", "rate": 0.25}
