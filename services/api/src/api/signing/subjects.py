"""What a signing request is about, beyond its PDF (port of src/lib/signing/subjects.ts). A plain request signs the document and nothing
else. A request over a locked årsredovisning version (annual_report_version_id) also binds the version's content hash, says in the BankID
app what the board member signs (the fiscal year and their role), requires the signer's BankID name to match the slot, and needs the version
to still wait for signatures: record_signing_signature re-checks that under lock, this is the early answer."""

import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_regex import js_re
from api.signing import repository

_WHITESPACE = js_re(r"\s+")


@dataclass(frozen=True, slots=True)
class SigningSubject:
  # The årsredovisning version's content hash, carried in userNonVisibleData.
  content_hash: str | None = None
  # The fiscal year an årsredovisning covers, for the BankID statement.
  period_start: str | None = None
  period_end: str | None = None


async def subject_for_signing(session: AsyncSession, request: Mapping[str, Any]) -> SigningSubject | Literal["SIGNING_SUBJECT_CHANGED"]:
  if not request["annual_report_version_id"]:
    return SigningSubject()
  version = await repository.annual_report_version(session, request["company_id"], request["annual_report_version_id"])
  if version is None or version["status"] != "ready_for_signature":
    return "SIGNING_SUBJECT_CHANGED"
  return SigningSubject(version["content_hash"], version["period_start"], version["period_end"])


def subject_statement(subject: SigningSubject, role_label: str | None, company_name: str) -> str | None:
  """The BankID statement of a board member signing the årsredovisning, or None for a plain request."""
  if not subject.content_hash:
    return None
  year = f" för räkenskapsåret {subject.period_start} till {subject.period_end}" if subject.period_start and subject.period_end else ""
  role = f" som {role_label.lower()}" if role_label else ""
  return f"Jag skriver under årsredovisningen för {company_name}{year}{role}."


def _tokens(value: str) -> list[str]:
  return [part for part in _WHITESPACE.split(unicodedata.normalize("NFC", value).lower().replace("-", " ")) if part]


def bankid_name_matches_slot(slot_name: str, given_name: str, surname: str) -> bool:
  """Whether the BankID name is the slot's name, the way the iXBRL splits it (the last word is the efternamn, the first the tilltalsnamn):
  the slot's surname is one of the BankID surnames and its first name one of the BankID given names, case-insensitive. Bolagsverket checks
  the names against the register (kontrollkod 1171), so a slot that does not match the signer's BankID would fail at filing."""
  slot = _tokens(slot_name)
  return len(slot) >= 2 and slot[-1] in _tokens(surname) and slot[0] in _tokens(given_name)
