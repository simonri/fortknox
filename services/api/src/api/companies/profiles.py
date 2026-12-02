"""Profiles: named starting points over the packages (port of the profile identity half of
src/lib/modules/profiles.ts, ported early by tenancy.delta.01 for the byrå's client profile choice).

A company stores the id and version of its profile (companies.profile_id, companies.profile_version); NULL is
"Standard (allt på)". Every published version stays in PROFILE_VERSIONS and is never edited. The per-package states
of each version, and the resolvers over them, come with the rest of profiles.ts (tenancy.api.07).
"""

from dataclasses import dataclass
from typing import Literal, TypeGuard, get_args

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


@dataclass(frozen=True, slots=True)
class ProfileDefinition:
  id: ProfileId
  # 1 for the first published version; each change appends the next.
  version: int
  # English display name.
  name: str
  # Swedish display name, as the user meets it.
  name_sv: str


PROFILE_VERSIONS: tuple[ProfileDefinition, ...] = (
  ProfileDefinition("sole-trader", 1, "Sole trader", "Enskild firma"),
  ProfileDefinition("limited-company-no-employees", 1, "Limited company without employees", "Aktiebolag utan anställda"),
  ProfileDefinition("limited-company-with-employees", 1, "Limited company with employees", "Aktiebolag med anställda"),
  ProfileDefinition("retail", 1, "Retail with a till or webshop", "Handel med kassa eller webbshop"),
  ProfileDefinition("association", 1, "Association", "Förening"),
  ProfileDefinition("standard", 1, "Standard (everything on)", "Standard (allt på)"),
)

_LATEST_BY_ID: dict[str, ProfileDefinition] = {}
for _definition in PROFILE_VERSIONS:
  _seen = _LATEST_BY_ID.get(_definition.id)
  if _seen is None or _definition.version > _seen.version:
    _LATEST_BY_ID[_definition.id] = _definition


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
