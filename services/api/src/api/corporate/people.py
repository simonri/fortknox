"""The people and companies of the Bolaget registers (port of src/lib/bolaget/people.ts): a `parties` row each (kind person or company,
origin 'bolaget'), plus identity and postal address in party_person_private.

The personnummer is stored three ways: encrypted (to print the aktiebok, ABL 5:5), as a keyed HMAC (to find the same person twice without
decrypting) and masked (what members and agents see). It is collected in the app only: the operation inputs never carry it, and nothing
here returns it except load_full_personnummer and load_full_identity, which only the printouts and tax returns for an owner or admin call."""

import hashlib
import hmac
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from datetime import date
from typing import Any, Final, Literal, TypedDict
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.bankid import decrypt_stored_personal_number, encrypt_personal_number, mask_personal_number
from api.auth.bankid_signer import normalize_signer_personal_number
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.rows import pg_error_code
from api.common.invariants.org_number import format_org_number_display, is_valid_org_number, normalize_org_number
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.corporate import repository
from api.corporate.types import PartyAddress, PartyKind, RegisterParty
from api.customers.personal_number_shape import looks_like_swedish_personal_number
from api.settings import settings

_UNIQUE_VIOLATION: Final = "23505"
_ORG_TAKEN_SV: Final = "Organisationsnumret finns redan på en annan motpart i företaget."
_NAME_SEPARATORS = js_re(r"[\s,]+")


class PartyRef(TypedDict, total=False):
  """A person or company of the registers: an existing party, or a new one by name."""

  party_id: str | None
  name: str | None
  kind: PartyKind | None
  org_number: str | None


class PartyRefError(Exception):
  def __init__(self, code: Literal["BOLAGET_PARTY_NOT_FOUND", "BOLAGET_PARTY_INVALID", "BOLAGET_PERSONNUMMER_IN_APP_ONLY"], message: str) -> None:
    self.code = code
    super().__init__(message)


def check_party_ref(ref: PartyRef, label: str) -> None:
  """What a reference must hold before anything is written; `label` names it in the refusal (e.g. "aktieägaren")."""
  if ref.get("party_id"):
    return
  name = js_trim(ref.get("name") or "")
  if not name:
    raise PartyRefError("BOLAGET_PARTY_INVALID", f"Ange {label}: en befintlig person eller ett namn.")
  org = js_trim(ref.get("org_number") or "")
  if org and looks_like_swedish_personal_number(org):
    raise PartyRefError("BOLAGET_PERSONNUMMER_IN_APP_ONLY", "Ett personnummer registreras bara i Fortknox, under Aktiebok, aldrig i ett anrop.")
  if org and not is_valid_org_number(org):
    raise PartyRefError("BOLAGET_PARTY_INVALID", f"Organisationsnumret för {name} är inte giltigt.")


async def assert_parties_in_company(session: AsyncSession, company_id: UUID, party_ids: Sequence[str | None]) -> None:
  """Fails when a referenced party id is not this company's."""
  wanted = {party_id for party_id in party_ids if party_id}
  if wanted.difference(await repository.parties_in_company(session, company_id, wanted)):
    raise PartyRefError("BOLAGET_PARTY_NOT_FOUND", "Personen eller företaget finns inte i bolagets register.")


def _hmac_key() -> bytes:
  if not settings.BANKID_ENCRYPTION_KEY:
    raise ValueError("BANKID_ENCRYPTION_KEY is required to store a personnummer")
  # A key of its own, derived from the encryption secret: the same bytes are never used for two purposes.
  return hmac.digest(bytes.fromhex(settings.BANKID_ENCRYPTION_KEY), b"accounted/party_person_private/hmac/v1", hashlib.sha256)


def personnummer_hmac(personnummer12: str) -> str:
  """Keyed HMAC-SHA256 of a 12-digit personnummer (hex)."""
  return hmac.new(_hmac_key(), personnummer12.encode(), hashlib.sha256).hexdigest()


def format_personnummer12(personnummer12: str) -> str:
  """YYYYMMDD-NNNN, the form the aktiebok prints."""
  return f"{personnummer12[:8]}-{personnummer12[8:]}"


def person_name_words(name: str) -> list[str]:
  """A person's name as the words in it, lower case and sorted: "Lindqvist, Karl Erik" is erik, karl, lindqvist. A word that stands twice
  is kept twice: "Anna Anna" is not "Anna"."""
  return sorted(word for word in _NAME_SEPARATORS.split(name.lower()) if word)


def match_register_person[T: Mapping[str, Any]](people: Sequence[T], name: str) -> T | None:
  """Which of the register people a typed name means, or None when it means nobody or could mean two. Three readings, the strictest that
  names anyone decides:
    1. the same name, whatever the case;
    2. the same words in another order: the company register writes "Lindqvist, Karl Erik", a person writes "Karl Erik Lindqvist";
    3. one name's words all found in the other, when the shorter has at least two: the registry carries every given name, a person the
       one in use ("Karl Lindqvist").
  The caller shows the match before anything is saved, and the person can say it is somebody else."""
  typed = js_trim(name).lower()
  if not typed:
    return None
  words = person_name_words(typed)

  def within(part: list[str], whole: list[str]) -> bool:
    return len(part) >= 2 and Counter(part) <= Counter(whole)

  def contained(display_name: str) -> bool:
    theirs = person_name_words(display_name)
    return within(words, theirs) or within(theirs, words)

  readings: tuple[Callable[[str], bool], ...] = (
    lambda display_name: js_trim(display_name).lower() == typed,
    lambda display_name: person_name_words(display_name) == words,
    contained,
  )
  for reading in readings:
    if found := [person for person in people if reading(person["display_name"])]:
      return found[0] if len(found) == 1 else None
  return None


async def find_register_person_by_name(session: AsyncSession, company_id: UUID, name: str) -> dict[str, str] | None:
  """The one person in the Bolaget registers a name means ({party_id, name}), or None. Only register people count (parties of origin
  'bolaget': the board members seeded from the registry and holders entered here), so a shareholder an agent names is the board member
  already there, and never a private customer or supplier who happens to share the name. A name that could mean two register people
  answers None: the caller picks one by id."""
  match = match_register_person(await repository.register_people(session, company_id), name)
  return {"party_id": match["id"], "name": match["display_name"]} if match else None


def _kind_of(ref: PartyRef) -> PartyKind:
  return "company" if ref.get("kind") == "company" or ref.get("org_number") else "person"


async def ensure_register_party(ctx: OperationContext, ref: PartyRef) -> str:
  """The id of the party a reference names, created when it is new. A company is found by its org number; a person by name when exactly one
  register person has it (find_register_person_by_name)."""
  if party_id := ref.get("party_id"):
    await assert_parties_in_company(ctx.session, ctx.company_id, [party_id])
    return party_id
  check_party_ref(ref, "personen")
  if _kind_of(ref) == "person" and (match := await find_register_person_by_name(ctx.session, ctx.company_id, ref.get("name") or "")):
    return match["party_id"]
  return await create_register_party(ctx, ref)


async def create_register_party(ctx: OperationContext, ref: PartyRef) -> str:
  """A new register party for a reference that names nobody already there (the caller has looked)."""
  check_party_ref(ref, "personen")
  return await repository.ensure_register_party(
    ctx.session,
    ctx.company_id,
    ctx.user_id,
    name=js_trim(ref.get("name") or ""),
    org_number=normalize_org_number(ref.get("org_number")),
    kind=_kind_of(ref),
  )


def _refused(code: str, message_sv: str | None = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, message_sv=message_sv)


async def rename_register_party(ctx: OperationContext, party_id: str, input_: Mapping[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """Change the name, or a company's organisationsnummer (None removes it), of somebody the registers name; the app's own form only, and the
  door asks for the owner or an administrator. For a party the aktiebok names, the database enters the change in the register as a dated
  note that says what the name or number was (parties_share_register_note, ABL 5:3 and 5:9). Keys not sent keep their value. A customer or
  supplier row of the same party keeps the name it has: this is the name the registers print.

  `dry_run` checks everything and writes nothing, so a caller that saves something else with the name can refuse both before either is
  written."""
  current = (await repository.parties_in_company(ctx.session, ctx.company_id, [party_id])).get(party_id)
  if current is None:
    return _refused("BOLAGET_PARTY_NOT_FOUND")
  name, org_number = current["display_name"], current["org_number"]
  if "name" in input_:
    name = js_trim(input_["name"] or "")
    if not name:
      return _refused("BOLAGET_PARTY_INVALID", "Ange ett namn.")
  if "org_number" in input_:
    typed = js_trim(input_["org_number"] or "")
    if typed and current["kind"] == "person":
      if looks_like_swedish_personal_number(typed):
        return _refused("BOLAGET_PERSONNUMMER_IN_APP_ONLY")
      return _refused("BOLAGET_PARTY_INVALID", "En person har inget organisationsnummer. Ange personnumret i fältet för personnummer.")
    org_number = normalize_org_number(typed)
    if typed and org_number is None:
      return _refused("BOLAGET_PARTY_INVALID", "Organisationsnumret är inte giltigt.")
  new = {"display_name": name, "org_number": org_number}
  changes = {key: value for key, value in new.items() if value != current[key]}
  outcome = OperationOutcome(ok=True, data={"party_id": party_id, "name": name, "org_number": org_number, "changed": bool(changes)})
  if not changes:
    return outcome
  # One live party per organisationsnummer and company: said before anything is written.
  if changes.get("org_number") and await repository.org_number_on_another_party(ctx.session, ctx.company_id, changes["org_number"], party_id):
    return _refused("BOLAGET_PARTY_INVALID", _ORG_TAKEN_SV)
  if dry_run:
    return outcome
  try:
    async with ctx.session.begin_nested():
      await repository.update_party(ctx.session, ctx.company_id, party_id, changes)
  except DBAPIError as e:
    # Another party took the number between the check above and the write.
    if pg_error_code(e) == _UNIQUE_VIOLATION:
      return _refused("BOLAGET_PARTY_INVALID", _ORG_TAKEN_SV)
    raise
  return outcome


_TEXT_PARTICULARS: Final = ("foreign_id", "address_line1", "address_line2", "postal_code", "city", "country", "email", "phone")


async def save_person_private(session: AsyncSession, company_id: UUID, party_id: str, input_: Mapping[str, Any]) -> OperationOutcome:
  """Save a register party's identity and address (the app's own form only): the personnummer in any accepted form (10 or 12 digits, with
  or without hyphen), birth_date and the text particulars. None or a blank clears a field; keys not sent keep their value. Data {party_id,
  personnummer_masked}."""
  if party_id not in await repository.parties_in_company(session, company_id, [party_id]):
    return _refused("BOLAGET_PARTY_NOT_FOUND")
  given = {key: js_trim(value or "") or None for key, value in input_.items()}
  values: dict[str, Any] = {key: given[key] for key in _TEXT_PARTICULARS if key in given}
  if values.get("country"):
    values["country"] = values["country"].upper()
  if "birth_date" in given:
    values["birth_date"] = date.fromisoformat(given["birth_date"]) if given["birth_date"] else None
  if "personnummer" in given:
    values |= dict.fromkeys(("personnummer_encrypted", "personnummer_hmac", "personnummer_masked"))
    if given["personnummer"]:
      full = normalize_signer_personal_number(input_["personnummer"])
      if full is None:
        return _refused("BOLAGET_PERSONNUMMER_INVALID")
      hashed = personnummer_hmac(full)
      if await repository.personnummer_on_another_party(session, company_id, hashed, party_id):
        return _refused("BOLAGET_PERSONNUMMER_TAKEN")
      values |= {
        "personnummer_encrypted": encrypt_personal_number(full),
        "personnummer_hmac": hashed,
        "personnummer_masked": mask_personal_number(full),
      }
  try:
    async with session.begin_nested():
      masked = await repository.save_person_private(session, company_id, party_id, values)
  except DBAPIError as e:
    if pg_error_code(e) == _UNIQUE_VIOLATION:
      return _refused("BOLAGET_PERSONNUMMER_TAKEN")
    raise
  return OperationOutcome(ok=True, data={"party_id": party_id, "personnummer_masked": masked})


def mask_foreign_id(foreign_id: str) -> str:
  """A foreign identity number as members and agents see it: all but the last four characters hidden, the way a personnummer is masked. A
  number of four characters or fewer shows only its last one."""
  value = js_trim(foreign_id)
  shown = 4 if len(value) > 4 else 1
  return "X" * (len(value) - shown) + value[-shown:]


async def load_register_parties(session: AsyncSession, company_id: UUID, party_ids: Sequence[str]) -> dict[str, RegisterParty]:
  """Register parties by id, with masked identity and address. Never the personnummer itself."""
  parties = await repository.parties_in_company(session, company_id, party_ids)
  particulars = await repository.person_particulars(session, company_id, party_ids) if parties else {}
  out: dict[str, RegisterParty] = {}
  for party_id in dict.fromkeys(party_ids):
    if (party := parties.get(party_id)) is None:
      continue
    private = particulars.get(party_id, {})
    address: PartyAddress | None = None
    if private.get("address_line1") or private.get("postal_code") or private.get("city"):
      address = {
        "line1": private["address_line1"],
        "line2": private["address_line2"],
        "postal_code": private["postal_code"],
        "city": private["city"],
        "country": private["country"],
      }
    foreign_id = js_trim(private.get("foreign_id") or "")
    is_person = party["kind"] == "person"
    out[party_id] = {
      "party_id": party_id,
      "name": party["display_name"],
      "kind": "person" if is_person else "company",
      "org_number": None if is_person else party["org_number"],
      "personnummer_masked": private.get("personnummer_masked"),
      "foreign_id_masked": mask_foreign_id(foreign_id) if foreign_id else None,
      "birth_date": private.get("birth_date"),
      "address": address,
      "email": private.get("email"),
    }
  return out


def _decrypted(encrypted: bytes) -> str | None:
  """None for a value that does not decrypt: it prints masked instead."""
  try:
    return format_personnummer12(decrypt_stored_personal_number(encrypted))
  except Exception:
    return None


async def load_full_personnummer(session: AsyncSession, company_id: UUID, party_ids: Sequence[str]) -> dict[str, str]:
  """The full personnummer (YYYYMMDD-NNNN) by party id, for the tax returns an owner or admin asks for. Never for an agent."""
  rows = await repository.identity_numbers(session, company_id, party_ids)
  return {party_id: number for party_id, encrypted, _ in rows if encrypted and (number := _decrypted(encrypted))}


async def load_full_identity(session: AsyncSession, company_id: UUID, party_ids: Sequence[str]) -> dict[str, str]:
  """The full identity number by party id for the aktiebok printouts an owner or admin asks for (ABL 5:5 p. 2): the personnummer
  (YYYYMMDD-NNNN), or the foreign identity number of a party that has no personnummer. Never for an agent. The tax returns keep to
  load_full_personnummer: a foreign number is not a personnummer there."""
  rows = await repository.identity_numbers(session, company_id, party_ids)
  numbers = {party_id: _decrypted(encrypted) if encrypted else js_trim(foreign_id or "") for party_id, encrypted, foreign_id in rows}
  return {party_id: number for party_id, number in numbers.items() if number}


def identity_text(party: RegisterParty, full_identity: Mapping[str, str] | None = None) -> str:
  """How a register party is identified in print (ABL 5:5 p. 2): the organisationsnummer of a company, the personnummer of a person (full
  for an owner or admin, else masked), or the other identity number of a party that has neither. A birth date stands in only when no number
  is on file."""
  if party["kind"] == "company" and party["org_number"]:
    return format_org_number_display(party["org_number"])
  number = (full_identity or {}).get(party["party_id"]) or party["personnummer_masked"] or party["foreign_id_masked"]
  if number:
    return number
  return "" if party["kind"] == "company" else party["birth_date"] or ""
