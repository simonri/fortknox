"""Duplicate matching for the customer and supplier register imports (port of src/lib/import/shared/register-match.ts), one
rule for the preview and the write.

Keys, strongest first: customer number, org number, e-mail, name. The first that finds records decides; when it finds
several the later ones narrow them down, and if they cannot, the first record is used. Two sides with different org numbers
never match, and neither do an individual and a business with an org number: the org number is the party's legal identity,
and the other keys are not."""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from api.common.invariants.org_number import party_org_key
from api.common.zod import js_trim
from api.sie.shared.column_utils import normalize_email, normalize_name_key

type RegisterMatchKey = Literal["customer_number", "org_number", "email", "name"]
type NameMatchPolicy = Literal["ask", "auto"]
type Party = Mapping[str, Any]

# 'ask': a match on name alone is a suggestion the user confirms per row, since two parties can share a name. 'auto': it
# counts like the other keys.
NAME_MATCH_POLICY: NameMatchPolicy = "ask"

_KEY_ORDER: tuple[RegisterMatchKey, ...] = ("customer_number", "org_number", "email", "name")
_JS_SPACES = re.compile("[\\s\ufeff]+")


@dataclass(frozen=True, slots=True)
class RegisterMatch:
  """`possible`: a name-only match under 'ask', shown to the user and never merged by itself."""

  record: dict[str, Any]
  matched_by: RegisterMatchKey
  possible: bool


def customer_match_row(row: Party) -> Party:
  """customerMatchRow: a customer row as the matcher sees it. An individual's personnummer is stored encrypted and is never
  a match key."""
  return {**row, "org_number": None} if row["customer_type"] == "individual" else row


def normalize_customer_number(value: str | None) -> str | None:
  return js_trim(value).lower() or None if value else None


def normalize_name_for_match(value: str | None) -> str | None:
  return normalize_name_key(_JS_SPACES.sub(" ", value) if value else None)


def _key(party: Party, key: RegisterMatchKey) -> str | None:
  value = party.get(key)
  match key:
    case "customer_number":
      return normalize_customer_number(value)
    case "org_number":
      return party_org_key(value)
    case "email":
      return normalize_email(value)
    case "name":
      return normalize_name_for_match(value)


def _is_individual(party: Party) -> bool:
  return party.get("customer_type") == "individual"


def _crosses_kind(row: Party, record: Party) -> bool:
  """An individual and a business with an org number, whichever of them is the row."""

  def business_with_org(party: Party) -> bool:
    return not _is_individual(party) and party_org_key(party.get("org_number")) is not None

  return (_is_individual(row) and business_with_org(record)) or (business_with_org(row) and _is_individual(record))


class RegisterMatcher:
  """createRegisterMatcher. Records are rows with id, name, org_number, email and, for customers, customer_number and
  customer_type."""

  def __init__(self, records: Iterable[dict[str, Any]], *, name_policy: NameMatchPolicy = NAME_MATCH_POLICY) -> None:
    self._name_policy = name_policy
    self._by_id: dict[str, dict[str, Any]] = {}
    # Key, then value, then record ids in insertion order.
    self._indexes: dict[RegisterMatchKey, dict[str, dict[str, None]]] = {key: {} for key in _KEY_ORDER}
    for record in records:
      self.add(record)

  def add(self, record: dict[str, Any]) -> None:
    """Index a record created or updated earlier in the same batch."""
    self._by_id[record["id"]] = record
    for key in _KEY_ORDER:
      if value := _key(record, key):
        self._indexes[key].setdefault(value, {})[record["id"]] = None

  def find(self, row: Party) -> RegisterMatch | None:
    """The best existing match for a row."""
    row_org = party_org_key(row.get("org_number"))
    pool: list[dict[str, Any]] | None = None
    decided_by: RegisterMatchKey | None = None
    for key in _KEY_ORDER:
      value = _key(row, key)
      ids = self._indexes[key].get(value) if value else None
      if not ids:
        continue
      candidates = [
        record
        for record in (self._by_id[id_] for id_ in ids)
        # An update earlier in the batch can have changed the value.
        if _key(record, key) == value
        and (pool is None or any(record is other for other in pool))
        and (row_org is None or (org := party_org_key(record.get("org_number"))) is None or org == row_org)
        and not _crosses_kind(row, record)
      ]
      if not candidates:
        continue
      decided_by = decided_by or key
      pool = candidates
      if len(candidates) == 1:
        break
    if not pool or decided_by is None:
      return None
    return RegisterMatch(pool[0], decided_by, possible=decided_by == "name" and self._name_policy == "ask")

  def resolve(self, row: Party, confirmed_id: str | None = None) -> dict[str, Any] | None:
    """The record execute writes this row onto, None to create it: a definite match, else the one the user confirmed."""
    found = self.find(row)
    if found is not None and not found.possible:
      return found.record
    confirmed = self._by_id.get(confirmed_id) if confirmed_id else None
    return confirmed if confirmed is not None and not _crosses_kind(row, confirmed) else None
