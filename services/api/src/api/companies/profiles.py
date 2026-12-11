"""Profiles: named starting points over the packages (api.companies.modules.packages); port of
src/lib/modules/profiles.ts (the identity half ported early by tenancy.delta.01 for the byrå's client profile choice,
the package states and resolvers by tenancy.api.06 for the capabilities resolver).

A profile says which switchable packages a company starts with on; Bokföring is always on and never named. A company
stores the id and version of its profile (companies.profile_id, companies.profile_version); NULL is "Standard (allt
på)", every package on, which is what every company that existed before profiles keeps. The company's own package
choices win over the profile (api.companies.modules.capabilities).

Versioned data: every published version stays in PROFILE_VERSIONS and is never edited. A change to a profile appends
the next version; a company keeps resolving the version it stored, so a new version can never take a package away from
a company that has one. New companies get the latest version. companies.profile_id has a CHECK on these ids, so adding
a profile is a migration that widens it.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, TypeGuard, get_args

from api.companies.forms import EntityTypeCode
from api.companies.modules.packages import PACKAGES, PackageDefinition, PackageId

type ProfileId = Literal[
  "sole-trader",
  "limited-company-no-employees",
  "limited-company-with-employees",
  "retail",
  "association",
  "standard",
]

PROFILE_IDS: tuple[ProfileId, ...] = get_args(ProfileId.__value__)

# The profile a company without a stored profile has: every package on.
STANDARD_PROFILE_ID: ProfileId = "standard"

type SwitchablePackageId = Literal[
  "bank",
  "customer-invoices",
  "supplier-invoices-and-payments",
  "receipts-and-documents",
  "expenses",
  "payroll",
  "assets",
  "pos-and-webshop",
]

type PackageDefault = Literal["on", "off"]


@dataclass(frozen=True, slots=True)
class ProfileDefinition:
  id: ProfileId
  # 1 for the first published version; each change appends the next.
  version: int
  # English display name.
  name: str
  # Swedish display name, as the user meets it.
  name_sv: str
  # Each switchable package's state when the company starts.
  packages: Mapping[SwitchablePackageId, PackageDefault]


_ALL_ON: dict[SwitchablePackageId, PackageDefault] = {
  "bank": "on",
  "customer-invoices": "on",
  "supplier-invoices-and-payments": "on",
  "receipts-and-documents": "on",
  "expenses": "on",
  "payroll": "on",
  "assets": "on",
  "pos-and-webshop": "on",
}


def _packages(**off: PackageDefault) -> Mapping[SwitchablePackageId, PackageDefault]:
  states = dict(_ALL_ON)
  for key, state in off.items():
    states[key.replace("_", "-")] = state  # type: ignore[index]
  return MappingProxyType(states)


# Every published version of every profile. Version 1 of each is the design's "Proposed profiles" table, row by row.
PROFILE_VERSIONS: tuple[ProfileDefinition, ...] = (
  ProfileDefinition(
    "sole-trader",
    1,
    "Sole trader",
    "Enskild firma",
    _packages(supplier_invoices_and_payments="off", expenses="off", payroll="off", assets="off", pos_and_webshop="off"),
  ),
  ProfileDefinition(
    "limited-company-no-employees",
    1,
    "Limited company without employees",
    "Aktiebolag utan anställda",
    _packages(payroll="off", assets="off", pos_and_webshop="off"),
  ),
  ProfileDefinition("limited-company-with-employees", 1, "Limited company with employees", "Aktiebolag med anställda", _packages(pos_and_webshop="off")),
  ProfileDefinition("retail", 1, "Retail with a till or webshop", "Handel med kassa eller webbshop", _packages(expenses="off", payroll="off")),
  ProfileDefinition(
    "association",
    1,
    "Association",
    "Förening",
    _packages(supplier_invoices_and_payments="off", payroll="off", assets="off", pos_and_webshop="off"),
  ),
  ProfileDefinition("standard", 1, "Standard (everything on)", "Standard (allt på)", _packages()),
)

_LATEST_BY_ID: dict[str, ProfileDefinition] = {}
for _definition in PROFILE_VERSIONS:
  _seen = _LATEST_BY_ID.get(_definition.id)
  if _seen is None or _definition.version > _seen.version:
    _LATEST_BY_ID[_definition.id] = _definition


# The latest version of every profile, in PROFILE_IDS order: what a picker offers.
PROFILES: tuple[ProfileDefinition, ...] = tuple(_LATEST_BY_ID[i] for i in PROFILE_IDS if i in _LATEST_BY_ID)


def is_profile_id(value: object) -> TypeGuard[ProfileId]:
  return isinstance(value, str) and value in PROFILE_IDS


def get_profile(profile_id: str, version: int | None = None) -> ProfileDefinition | None:
  """One profile version: the exact one asked for, or the latest when no version is given. None for an id or
  version this code does not know."""
  if version is None:
    return _LATEST_BY_ID.get(profile_id)
  return next((d for d in PROFILE_VERSIONS if d.id == profile_id and d.version == version), None)


def latest_profile(profile_id: ProfileId) -> ProfileDefinition:
  """The latest version of a known profile."""
  return _LATEST_BY_ID[profile_id]


def packages_off_in(profile: ProfileDefinition) -> list[PackageId]:
  """The switchable packages a profile starts with off, in package order."""
  return [p.id for p in PACKAGES if p.switchable and profile.packages.get(p.id) == "off"]  # type: ignore[call-overload]


@dataclass(frozen=True, slots=True)
class StoredProfile:
  """What a company stored: companies.profile_id and companies.profile_version."""

  id: str | None
  version: int | None


@dataclass(frozen=True, slots=True)
class ResolvedProfile:
  definition: ProfileDefinition
  # stored: the company's own profile row. implicit: none is stored, so "Standard (allt på)" applies. An id or version
  # this code does not know (a newer row read by an older deploy) also reads as implicit Standard: a reader must never
  # hide a package on a guess.
  source: Literal["stored", "implicit"]


def resolve_stored_profile(stored: StoredProfile | None) -> ResolvedProfile:
  # The CHECK stores id and version together; either one missing is no profile.
  if stored is not None and stored.id and stored.version:
    found = get_profile(stored.id, stored.version)
    if found is not None:
      return ResolvedProfile(found, "stored")
  return ResolvedProfile(latest_profile(STANDARD_PROFILE_ID), "implicit")


def package_switched_off(pkg: PackageDefinition, profile: ProfileDefinition, choice: bool | None) -> Literal["turned_off_by_company", "off_in_profile"] | None:
  """Why a package is switched off, or None when it is on: the company's own choice wins both ways, else the profile's
  default decides. Bokföring is never off. The one rule the resolver and the start gate both apply."""
  if not pkg.switchable:
    return None
  if choice is False:
    return "turned_off_by_company"
  if choice is None and profile.packages.get(pkg.id) == "off":  # type: ignore[call-overload]
    return "off_in_profile"
  return None


# The profile each legal form starts with on public signup (ported early by tenancy.delta.07 for createCompanyCore).
# Typed over every form, so a new legal form does not type-check until it names one.
_SIGNUP_PROFILE_BY_FORM: dict[EntityTypeCode, ProfileId] = {
  "aktiebolag": "limited-company-no-employees",
  "enskild_firma": "sole-trader",
  "ideell_forening": "association",
  "ekonomisk_forening": "association",
  "bostadsrattsforening": "association",
}


def derive_signup_profile(entity_type: object) -> ProfileId | None:
  """The profile public signup derives from the onboarding answers, with no extra step: an aktiebolag starts as
  "Aktiebolag utan anställda", an enskild firma as "Enskild firma", an ideell or ekonomisk förening as "Förening". The
  first employee, kassa or supplier invoice later brings a suggestion. F-skatt and moms, the other onboarding answers,
  decide nothing today: no proposed profile differs by them. None for an unknown legal form."""
  if not isinstance(entity_type, str):
    return None
  return _SIGNUP_PROFILE_BY_FORM.get(entity_type)  # type: ignore[call-overload]
