"""The profile a new company gets from its onboarding answers (port of src/lib/modules/signup-profile.ts, ported early
by tenancy.delta.07 for createCompanyCore): public signup has no extra step, the profile follows from the legal form
the onboarding already asks for (api.companies.profiles.derive_signup_profile).

Dark by default. Company creation always records the derived profile as a suggestion (companies.suggested_profile_id
and version), which switches nothing. It becomes the company's profile (companies.profile_id) only on public signup
and only while the instance sets FORTKNOX_PROFILES_APPLY_ON_SIGNUP (`true` or `1`). Unset, a new public signup keeps
profile_id NULL, "Standard (allt på)", and sees exactly what signups see today. The operator sets it after confirming
the package and profile lists. A byrå's client company never takes the derived profile: the byrå picks one in its
invite form.
"""

from dataclasses import dataclass

from api.common.zod import js_trim
from api.companies.profiles import ProfileId, derive_signup_profile, latest_profile


def profiles_apply_on_signup() -> bool:
  """PROFILES_APPLY_ON_SIGNUP: public signup applies the derived profile. Off unless `true` or `1`."""
  from api.settings import settings

  return js_trim(settings.PROFILES_APPLY_ON_SIGNUP or "").lower() in ("true", "1")


@dataclass(frozen=True, slots=True)
class SignupProfileColumns:
  """The companies columns company creation writes for the derived profile."""

  suggested_profile_id: ProfileId
  suggested_profile_version: int
  profile_id: ProfileId | None = None
  profile_version: int | None = None


def signup_profile_columns(entity_type: object, apply: bool) -> SignupProfileColumns | None:
  """The columns to write for a new company of this legal form: the derived profile as a suggestion, and as the
  company's profile too when `apply`. None when the legal form derives no profile."""
  derived = derive_signup_profile(entity_type)
  if derived is None:
    return None
  version = latest_profile(derived).version
  if apply:
    return SignupProfileColumns(suggested_profile_id=derived, suggested_profile_version=version, profile_id=derived, profile_version=version)
  return SignupProfileColumns(suggested_profile_id=derived, suggested_profile_version=version)
