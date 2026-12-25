"""Port of src/lib/mileage/__tests__/counter-accounts.test.ts (8): the accounts a milersättning verifikat may credit."""

import pytest
from api.companies.entity_type import EntityType
from api.expenses.mileage_counter_accounts import ResolvedMileageCounterAccount, is_owner_deposit, mileage_counter_accounts, resolve_mileage_counter_account


class TestMileageCounterAccounts:
  def test_credits_an_enskild_firma_owners_own_trips_to_2018_never_a_liability(self) -> None:
    assert mileage_counter_accounts("enskild_firma", True) == ["2018", "1930"]

  def test_keeps_skuld_till_anstallda_for_an_employee_of_an_enskild_firma(self) -> None:
    assert mileage_counter_accounts("enskild_firma", False) == ["2820", "1930"]

  @pytest.mark.parametrize("owner_trips", [True, False])
  def test_leaves_an_aktiebolag_on_2820_the_shareholder_account_or_1930(self, owner_trips: bool) -> None:
    assert mileage_counter_accounts("aktiebolag", owner_trips) == ["2820", "2893", "1930"]

  @pytest.mark.parametrize("entity_type", ["ideell_forening", "ekonomisk_forening"])
  def test_gives_a_forening_no_owner_account(self, entity_type: EntityType) -> None:
    assert mileage_counter_accounts(entity_type, True) == ["2820", "1930"]


class TestResolveMileageCounterAccount:
  def test_uses_the_form_default_when_nothing_is_requested(self) -> None:
    assert resolve_mileage_counter_account("enskild_firma", True).account == "2018"
    assert resolve_mileage_counter_account("aktiebolag", True, None).account == "2820"

  def test_accepts_an_allowed_choice(self) -> None:
    assert resolve_mileage_counter_account("enskild_firma", True, "1930").account == "1930"

  def test_refuses_an_account_the_form_does_not_allow_for_the_trips(self) -> None:
    assert resolve_mileage_counter_account("enskild_firma", True, "2820") == ResolvedMileageCounterAccount(None, ["2018", "1930"])
    assert resolve_mileage_counter_account("aktiebolag", True, "2018") == ResolvedMileageCounterAccount(None, ["2820", "2893", "1930"])


class TestIsOwnerDeposit:
  def test_is_the_enskild_firma_owner_insattning_only(self) -> None:
    assert is_owner_deposit("enskild_firma", "2018")
    assert not is_owner_deposit("enskild_firma", "2820")
    assert not is_owner_deposit("aktiebolag", "2893")
