"""The public check behind /verifiera (port of src/lib/signing/verify.ts): is this file a copy that was signed through Fortknox? The
browser hashes the file and sends only its SHA-256; it is looked up as a completed request's signed copy (the archived document's
sha256_hash) or as the original its BankID signatures carry.

The answer says only what the signed copy's own Signeringsbevis page already prints to whoever holds the file: the title, the company, who
signed (their BankID name and role) and when. Never a personnummer, an email or an id. An exact hash is the only key, so a lookup finds
nothing for anyone without the file."""

import re
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.zod import js_trim
from api.signing import repository

_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


def is_sha256_hex(value: str) -> bool:
  return _SHA256_HEX.fullmatch(value) is not None


async def verify_signed_file(session: AsyncSession, sha256: str) -> dict[str, Any] | None:
  """{match, title, company_name, completed_at, signers} of the completed signing this file belongs to, or None. The caller has no
  account."""
  digest = js_trim(sha256).lower()
  if not is_sha256_hex(digest):
    return None
  by_signed_copy = await repository.completed_by_signed_copy(session, digest)
  request = by_signed_copy or await repository.completed_by_original(session, digest)
  if request is None or not request["completed_at"]:
    return None
  company = await repository.company_name_and_team(session, request["company_id"])
  if company is None:
    return None
  return {
    "match": "signed_copy" if by_signed_copy else "original",
    "title": request["title"],
    "company_name": js_trim(company["name"] or "") or "Företaget",
    "completed_at": request["completed_at"],
    "signers": [
      {
        "name": js_trim(" ".join(part for part in (s["bankid_given_name"], s["bankid_surname"]) if part)),
        "role_label": s["role_label"],
        "signed_at": s["signed_at"],
      }
      for s in await repository.signed_signers(session, request["id"])
    ],
  }
