"""Port of src/lib/documents/inbox-address.ts: the company's document inbox address and its name slug.

Mail sent or forwarded to the address becomes an inbox item (each attachment, or the mail body itself when there is
none). One definition for every agent-facing read (the briefing, gnubok_list_inbox_items, the Kvittojakten worklist,
the company context and Arkiv resources).
"""

import re
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.documents import repository
from api.settings import settings

_FOLD = {"å": "a", "ä": "a", "ö": "o", "é": "e", "è": "e", "ê": "e", "à": "a", "â": "a", "ü": "u", "ñ": "n"}


async def resolve_inbox_address(session: AsyncSession, company_id: UUID | str) -> str | None:
  """The active inbox's local part at the inbound domain (Accounted's RESEND_INBOUND_DOMAIN, here
  MAIL_INBOUND_DOMAIN). None without a domain, without an active inbox, or when the read fails: the address always
  rides along with another read and is never a reason to fail it."""
  domain = settings.MAIL_INBOUND_DOMAIN
  if not domain:
    return None
  try:
    read = await repository.fetch(
      session,
      "SELECT local_part FROM company_inboxes WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND status = 'active' LIMIT 2",
      {"c": str(company_id)},
    )
  except Exception:
    return None
  # maybeSingle(): no row is null, and so is the error several rows raise.
  if read.error is not None or len(read.rows) != 1:
    return None
  local_part = read.rows[0].get("local_part")
  if not local_part:
    return None
  return f"{local_part}@{domain}"


def inbox_slug_for_name(name: str | None) -> str:
  """The slug public.generate_inbox_local_part() builds before its random suffix (company_inboxes.slug_seed):
  Swedish vowels and a few accents folded, lowercased, every other run one hyphen, at most 24 characters, `company`
  when nothing is left."""
  slug = re.sub(r"[åäöéèêàâüñ]", lambda m: _FOLD.get(m.group(0), m.group(0)), (name or "").lower())
  slug = re.sub(r"^-+|-+\Z", "", re.sub(r"[^a-z0-9]+", "-", slug))
  slug = re.sub(r"-+\Z", "", slug[:24])
  return slug or "company"


def inbox_address_carries_name(address: str, company_name: str | None) -> bool:
  """Whether the address (or its local part) still slugs the company's current name. A rename leaves the address
  alone on purpose, so after one this is False and an owner or admin may mint one with the new name."""
  at = address.find("@")
  local_part = (address[:at] if at >= 0 else address).split("+")[0]
  # The stored slug_seed is the local part without its `-xxxx` suffix.
  return re.sub(r"-[^-]+\Z", "", local_part, count=1) == inbox_slug_for_name(company_name)


def tag_inbox_address(address: str, tag: Literal["lev", "ver"]) -> str:
  """`acme-7f3k@in.example` with `lev` gives `acme-7f3k+lev@in.example`: the webhook files on the part before the
  first `+`, so the tag only declares the kind. An address without a local part is returned as is."""
  at = address.rfind("@")
  if at <= 0:
    return address
  return f"{address[:at]}+{tag}{address[at:]}"
