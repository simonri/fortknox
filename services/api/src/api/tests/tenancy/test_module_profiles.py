"""Port of src/lib/modules/__tests__/profiles.test.ts at the f55bc8614 pin (11 cases, 11 ported).

The profiles (api.companies.profiles): versioned data over the packages, exactly the Profiles and Suggestions design's
proposed table (2026-10-16), naming only packages that exist and that a company can switch. "Freezes the data" is a
frozen dataclass in a tuple with a read-only mapping of packages.
"""

import dataclasses

import pytest
from api.companies.modules.packages import PACKAGE_IDS, PACKAGES
from api.companies.profiles import (
  PROFILE_IDS,
  PROFILE_VERSIONS,
  PROFILES,
  STANDARD_PROFILE_ID,
  ResolvedProfile,
  StoredProfile,
  derive_signup_profile,
  get_profile,
  is_profile_id,
  latest_profile,
  packages_off_in,
  resolve_stored_profile,
)

SWITCHABLE = [p.id for p in PACKAGES if p.switchable]


class TestProfileDefinitions:
  def test_names_only_packages_that_exist_every_switchable_one_and_never_the_always_on_bokforing(self) -> None:
    known = set(PACKAGE_IDS)
    for definition in PROFILE_VERSIONS:
      named = list(definition.packages)
      label = f"{definition.id} v{definition.version}"
      assert [i for i in named if i not in known] == [], f"{label} names an unknown package"
      assert sorted(named) == sorted(SWITCHABLE), label
      assert "bookkeeping" not in named, definition.id
      for state in definition.packages.values():
        assert state in ("on", "off")

  def test_numbers_the_versions_of_each_profile_1_2_3_with_no_gap_or_repeat_and_offers_the_latest_of_each_in_profile_ids_order(self) -> None:
    for profile_id in PROFILE_IDS:
      versions = [d.version for d in PROFILE_VERSIONS if d.id == profile_id]
      assert versions == [i + 1 for i in range(len(versions))], profile_id
      assert latest_profile(profile_id).version == max(versions)
    assert {d.id for d in PROFILE_VERSIONS} == set(PROFILE_IDS)
    assert [p.id for p in PROFILES] == list(PROFILE_IDS)

  def test_is_the_design_table_which_packages_each_profile_starts_with_off(self) -> None:
    assert {p.name_sv: packages_off_in(p) for p in PROFILES} == {
      "Enskild firma": ["supplier-invoices-and-payments", "expenses", "payroll", "assets", "pos-and-webshop"],
      "Aktiebolag utan anställda": ["payroll", "assets", "pos-and-webshop"],
      "Aktiebolag med anställda": ["pos-and-webshop"],
      "Handel med kassa eller webbshop": ["expenses", "payroll"],
      "Förening": ["supplier-invoices-and-payments", "payroll", "assets", "pos-and-webshop"],
      "Standard (allt på)": [],
    }

  def test_has_an_english_and_a_swedish_name_for_every_profile_and_standard_keeps_every_package_on(self) -> None:
    for p in PROFILES:
      assert len(p.name) > 0, p.id
      assert len(p.name_sv) > 0, p.id
    assert packages_off_in(latest_profile(STANDARD_PROFILE_ID)) == []
    assert latest_profile(STANDARD_PROFILE_ID).name_sv == "Standard (allt på)"

  def test_freezes_the_data(self) -> None:
    assert isinstance(PROFILE_VERSIONS, tuple)
    with pytest.raises(dataclasses.FrozenInstanceError):
      PROFILE_VERSIONS[0].version = 2  # type: ignore[misc]
    with pytest.raises(TypeError):
      PROFILE_VERSIONS[0].packages["payroll"] = "off"  # type: ignore[index]


class TestGetProfileAndIsProfileId:
  def test_finds_an_exact_version_the_latest_without_one_and_nothing_it_does_not_know(self) -> None:
    retail = get_profile("retail", 1)
    assert retail is not None and retail.name_sv == "Handel med kassa eller webbshop"
    latest = get_profile("retail")
    assert latest is not None and latest.version == latest_profile("retail").version
    assert get_profile("retail", 99) is None
    assert get_profile("freelancer") is None
    assert is_profile_id("association") is True
    assert is_profile_id("Association") is False
    assert is_profile_id(None) is False


class TestResolveStoredProfile:
  def test_reads_no_stored_profile_as_the_implicit_standard_so_a_company_from_before_profiles_keeps_every_package(self) -> None:
    for stored in (None, StoredProfile(id=None, version=None)):
      resolved = resolve_stored_profile(stored)
      assert resolved.source == "implicit"
      assert resolved.definition.id == "standard"

  def test_reads_the_stored_id_at_its_stored_version(self) -> None:
    sole_trader = get_profile("sole-trader", 1)
    assert sole_trader is not None
    assert resolve_stored_profile(StoredProfile(id="sole-trader", version=1)) == ResolvedProfile(sole_trader, "stored")

  def test_reads_an_id_or_version_this_code_does_not_know_as_standard_rather_than_hiding_on_a_guess(self) -> None:
    unknown_version = resolve_stored_profile(StoredProfile(id="sole-trader", version=7))
    assert unknown_version.source == "implicit"
    assert unknown_version.definition.id == "standard"
    assert resolve_stored_profile(StoredProfile(id="freelancer", version=1)).source == "implicit"
    assert resolve_stored_profile(StoredProfile(id="sole-trader", version=None)).source == "implicit"


class TestDeriveSignupProfile:
  def test_derives_the_profile_from_the_legal_form_the_onboarding_asked_for(self) -> None:
    assert derive_signup_profile("aktiebolag") == "limited-company-no-employees"
    assert derive_signup_profile("enskild_firma") == "sole-trader"
    assert derive_signup_profile("ideell_forening") == "association"
    assert derive_signup_profile("ekonomisk_forening") == "association"

  def test_derives_nothing_from_a_legal_form_it_does_not_know(self) -> None:
    assert derive_signup_profile("handelsbolag") is None
    assert derive_signup_profile(None) is None
