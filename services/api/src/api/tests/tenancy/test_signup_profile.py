"""Port of src/lib/modules/__tests__/signup-profile.test.ts (3 cases; signup-profile.ts ported early by
tenancy.delta.07): the derived signup profile and its flag, recorded as a suggestion always, applied only while
PROFILES_APPLY_ON_SIGNUP is on, which it is not by default."""

import pytest
from api.companies.signup_profile import SignupProfileColumns, profiles_apply_on_signup, signup_profile_columns
from api.settings import settings


class TestProfilesApplyOnSignup:
  def test_is_off_unless_the_instance_sets_true_or_1(self, monkeypatch: pytest.MonkeyPatch) -> None:
    for value in ["", "false", "0", "no", "yes", "on"]:
      monkeypatch.setattr(settings, "PROFILES_APPLY_ON_SIGNUP", value)
      assert profiles_apply_on_signup() is False, value
    for value in ["true", "1", " TRUE "]:
      monkeypatch.setattr(settings, "PROFILES_APPLY_ON_SIGNUP", value)
      assert profiles_apply_on_signup() is True, value


class TestSignupProfileColumns:
  def test_records_the_derived_profile_as_a_suggestion_and_as_the_profile_only_when_applied(self) -> None:
    assert signup_profile_columns("aktiebolag", False) == SignupProfileColumns(
      suggested_profile_id="limited-company-no-employees", suggested_profile_version=1
    )
    assert signup_profile_columns("enskild_firma", True) == SignupProfileColumns(
      suggested_profile_id="sole-trader", suggested_profile_version=1, profile_id="sole-trader", profile_version=1
    )

  def test_writes_nothing_for_a_legal_form_that_derives_no_profile(self) -> None:
    assert signup_profile_columns("handelsbolag", True) is None
