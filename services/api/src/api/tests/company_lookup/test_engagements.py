"""The BankID engagements offered under "Lägg till företag" (port of src/lib/company-lookup/__tests__/engagements.test.ts)."""

from typing import Any

import pytest
from api.company_lookup.engagements import addable_engagements, is_ceased_company_status, may_have_bankid_engagements

# Synthetic identifiers only.
OWN_AB = "5560125790"
OWN_PNR = "8001011231"


def role(number: str = "5569999990", **overrides: Any) -> dict[str, Any]:
  return {
    "companyId": 1,
    "companyRegistrationNumber": number,
    "legalName": "Exempel AB",
    "legalEntityType": "Aktiebolag",
    "positionTypes": ["boardMember"],
    "positionDescriptions": ["Styrelseledamot"],
    "positionStart": "2015-01-01",
    "positionEnd": None,
    **overrides,
  }


class TestIsCeasedCompanyStatus:
  @pytest.mark.parametrize("status", [None, ""])
  def test_a_missing_status_is_an_active_company(self, status: str | None) -> None:
    assert is_ceased_company_status(status) is False

  @pytest.mark.parametrize(
    "status",
    [
      "Deregistered",
      "DeregisteredNewHolder",
      "DissolvedByMergerProcedure",
      "BankruptcyProceedingsTerminated",
      "LiquidationTerminated",
      "CompanyStruckOff",
      "CompanyStruckOffOwnRequest",
      "CompanyStruckOffByRegistrationOffice",
      "CompanyStruckOffTradeRegisterAct",
    ],
  )
  def test_flags_every_terminal_status_seen_in_production(self, status: str) -> None:
    assert is_ceased_company_status(status) is True

  @pytest.mark.parametrize(
    "status",
    [
      "LiquidationDecided",
      "BankruptcyProceedingsCommenced",
      "ReorganizationOfBusinessCommenced",
      "ReorganizationOfBusinessEnded",
      "LiquidationEnds",
      "BankruptcyTerminatedWithSurplus",
      "AcquisitionTerminated",
    ],
  )
  def test_keeps_companies_that_are_mid_proceeding_or_outlive_the_event(self, status: str) -> None:
    assert is_ceased_company_status(status) is False

  @pytest.mark.parametrize("status", ["SomeFutureStatus", "Aktivt"])
  def test_fails_open_on_a_status_it_does_not_know(self, status: str) -> None:
    assert is_ceased_company_status(status) is False


class TestAddableEngagements:
  def test_offers_an_active_company_the_user_does_not_have_yet(self) -> None:
    assert addable_engagements([role()], [OWN_AB]) == [role()]

  @pytest.mark.parametrize("status", ["Deregistered", "DissolvedByMergerProcedure", "LiquidationTerminated"])
  def test_drops_companies_that_no_longer_exist(self, status: str) -> None:
    assert addable_engagements([role(companyStatus=status)], [OWN_AB]) == []

  def test_keeps_a_company_in_an_ongoing_proceeding(self) -> None:
    in_liquidation = role(companyStatus="LiquidationDecided")
    assert addable_engagements([in_liquidation], []) == [in_liquidation]

  def test_leaves_out_the_companies_the_user_already_has_whatever_the_formatting(self) -> None:
    assert addable_engagements([role(OWN_AB)], ["556012-5790"]) == []

  @pytest.mark.parametrize("stored", [OWN_PNR, "19800101-1231"])
  def test_matches_a_sole_traders_16_digit_tic_number_to_the_stored_personnummer(self, stored: str) -> None:
    own_firm = role(f"19{OWN_PNR}0001", legalEntityType="Enskild näringsidkare", positionTypes=["owner"])
    assert addable_engagements([own_firm], [stored]) == []

  def test_drops_a_position_the_register_has_closed_and_keeps_one_with_no_end(self) -> None:
    unended = role("5569999995")
    del unended["positionEnd"]
    assert addable_engagements([role("5569999994", positionEnd="2019-06-30"), unended], []) == [unended]

  def test_keeps_an_engagement_whose_registration_number_cannot_be_keyed(self) -> None:
    unkeyed = role("80200000000001")
    assert addable_engagements([unkeyed], [OWN_AB]) == [unkeyed]

  @pytest.mark.parametrize("roles", [None, {"companyRoles": []}, "roles"])
  def test_reads_anything_but_a_list_as_no_engagements(self, roles: Any) -> None:
    assert addable_engagements(roles, [OWN_AB]) == []

  def test_leaves_only_the_live_unadded_company_in_the_reported_mix(self) -> None:
    board = role("5569999998", legalEntityType="Bostadsrättsförening")
    roles = [
      role(OWN_AB),
      role("5569999996", companyStatus="CompanyStruckOff"),
      role("5569999997", companyStatus="BankruptcyProceedingsTerminated"),
      board,
    ]
    assert addable_engagements(roles, [OWN_AB, None]) == [board]


class TestMayHaveBankIdEngagements:
  @pytest.mark.parametrize(
    "app_metadata",
    # Unlinking keeps the key, and the stored engagements stay.
    [{"bankid_linked": True}, {"bankid_pending": True, "has_password": False}, {"bankid_linked": False, "has_password": True}],
  )
  def test_is_true_for_an_account_that_has_been_through_bankid(self, app_metadata: dict[str, Any]) -> None:
    assert may_have_bankid_engagements(app_metadata) is True

  @pytest.mark.parametrize("app_metadata", [{"provider": "email", "providers": ["email"]}, {}, None])
  def test_is_false_for_an_account_that_never_used_bankid(self, app_metadata: dict[str, Any] | None) -> None:
    assert may_have_bankid_engagements(app_metadata) is False
