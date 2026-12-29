"""Roles and firmateckning read from the registry snapshot the company already has (companies.tic_snapshot, the cached TIC
profile): no registry call is made (port of src/lib/bolaget/tic-seed.ts).

The snapshot is unvalidated registry JSON whose shape changes outside our migrations, so every field is read defensively and
anything unrecognised is left out rather than guessed."""

import re
from typing import Any, Final, TypedDict

from api.common.zod import js_trim
from api.corporate.types import CompanyRoleKind, PartyKind
from api.parties.ledger_key import has_legal_form


class SeedRole(TypedDict):
  name: str
  kind: PartyKind
  role: CompanyRoleKind
  valid_from: str | None
  valid_to: str | None
  # The registry's own wording, kept in details.
  position: str | None


# Registry position (type or Swedish description) to a role. Order matters: the specific before the general. A lay auditor
# (lekmannarevisor) is not one of the roles kept here.
_POSITION_RULES: Final[tuple[tuple[re.Pattern[str], CompanyRoleKind | None], ...]] = tuple(
  (re.compile(pattern, re.IGNORECASE), role)
  for pattern, role in (
    (r"vice\s*verkst|deputy\s*ceo|deputyceo|vice\s*vd", "vice_vd"),
    (r"verkst[aä]llande\s*direkt|^ceo\Z|externalceo|extern\s*vd|^vd\Z", "vd"),
    (r"ordf[oö]rande|chair", "styrelseordforande"),
    (r"styrelsesuppleant|^suppleant\Z|deputy\s*board|deputyboardmember", "styrelsesuppleant"),
    (r"huvudansvarig\s*revisor|principal\s*auditor|principalauditor", "huvudansvarig_revisor"),
    (r"revisorssuppleant|deputy\s*auditor|deputyauditor", "revisorssuppleant"),
    (r"lekmannarevisor|lay\s*auditor", None),
    (r"revisor|auditor", "revisor"),
    (r"firmatecknare|signatory", "sarskild_firmatecknare"),
    (r"styrelseledamot|^ledamot\Z|board\s*member|boardmember", "styrelseledamot"),
  )
)
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def role_from_position(position_type: Any, description: Any) -> CompanyRoleKind | None:
  for text in (description, position_type):
    trimmed = js_trim(text) if isinstance(text, str) else ""
    if not trimmed:
      continue
    for pattern, role in _POSITION_RULES:
      if pattern.search(trimmed):
        return role
  return None


def _iso_day(value: Any) -> str | None:
  day = value[:10] if isinstance(value, str) else ""
  return day if _ISO_DATE.fullmatch(day) else None


def _text_of(value: Any) -> str | None:
  return js_trim(value) or None if isinstance(value, str) else None


def _rows(snapshot: Any, key: str) -> list[Any]:
  rows = snapshot.get(key) if isinstance(snapshot, dict) else None
  return rows if isinstance(rows, list) else []


def lists_representatives(snapshot: Any) -> bool:
  """Whether the snapshot lists any representative, answered or kept from the last answered fetch, named or not (a role a company
  holds has no person's name). An empty or missing list is nothing to seed the board from: a failed detail call
  (incompleteSections), a registry without the board yet and a snapshot without the detail calls all look like that."""
  return len(_rows(snapshot, "representatives")) > 0


def roles_from_tic_snapshot(snapshot: Any) -> list[SeedRole]:
  """The roles the snapshot names, one per person and role; a row without a name is left out."""
  out: list[SeedRole] = []
  seen: set[tuple[str, CompanyRoleKind]] = set()
  for r in _rows(snapshot, "representatives"):
    if not isinstance(r, dict):
      continue
    company = _text_of(r.get("roleByCompanyName"))
    name = _text_of(r.get("name")) or _text_of(r.get("roleByPersonName")) or company
    if not name:
      continue
    position_type, description = _text_of(r.get("positionType")), _text_of(r.get("positionDescription"))
    role = role_from_position(position_type, description)
    if role is None or (name.lower(), role) in seen:
      continue
    seen.add((name.lower(), role))
    out.append(
      {
        "name": name,
        "kind": "company" if company or has_legal_form(name) else "person",
        "role": role,
        "valid_from": _iso_day(r.get("positionStart")),
        "valid_to": _iso_day(r.get("positionEnd")),
        "position": description or position_type,
      }
    )
  return out


def signatory_rules_from_tic_snapshot(snapshot: Any) -> list[str]:
  """The firmateckning texts the snapshot names. Bolagsverket's text carries ">" list markers and runs several "Firman tecknas ..."
  clauses together; each clause becomes its own rule, each once (the same cleaning the settings page's company profile does)."""
  out: list[str] = []
  for row in _rows(snapshot, "signatory"):
    description = _text_of(row.get("description")) if isinstance(row, dict) else None
    if not description:
      continue
    normalised = js_trim(re.sub(r"\s+", " ", description.replace(">", " ")))
    for clause in re.split(r"(?=Firman tecknas)", normalised):
      text = js_trim(clause)
      if text and text not in out:
        out.append(text)
  return out
