"""One-time link codes and the phone-link lifecycle (port of src/extensions/general/whatsapp-inbox/lib/linking.ts).

The code proves control of an account (minted in an authenticated settings panel) and sending it proves possession of the phone; the
webhook binds the two. The raw code exists only in the user's chat; the row stores its peppered hash (phone_crypto.hash_secret).
"""

import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import js_slice
from api.common.js_regex import js_re
from api.common.logger import create_logger
from api.common.zod import js_trim
from api.whatsapp import repository
from api.whatsapp.phone_crypto import encrypt_phone, hash_phone, hash_secret, mask_phone
from api.whatsapp.rows import PhoneLink, iso_ms

log = create_logger("whatsapp-inbox/linking")

# No I/L/O/U, no 0/1: codes survive being read aloud or retyped.
CODE_ALPHABET: Final = "ABCDEFGHJKMNPQRSTVWXYZ23456789"
CODE_PREFIX: Final = "AC-"
CODE_LENGTH: Final = 6
CODE_TTL: Final = timedelta(minutes=10)
# Codes one account may mint inside the TTL window. The panel mints one per visit; anything above this is a script.
MAX_CODES_PER_TTL_WINDOW: Final = 5
SERVICE_WINDOW: Final = timedelta(hours=24)

_WHITESPACE = js_re(r"\s+")
_CODE = re.compile(r"(AC-?)?([A-Z2-9]{6})")

type Transient = Literal["transient_error"]


def hash_link_code(code: str) -> str:
  return hash_secret(code)


class LinkCodeRateLimitError(Exception):
  """mint_link_code: the caller is minting far too fast."""

  def __init__(self) -> None:
    super().__init__("Too many link codes requested")


def normalize_link_code(given: str | None) -> str | None:
  """The canonical code ('AC-7KP4QF') a chat message is, or None when it does not look like one. Forgiving on formatting, but a bare
  6-character body without the prefix must contain a digit: otherwise a greeting built from alphabet letters ('hej hej') would read as
  a code and earn a confusing M2 instead of the M1 greeting."""
  if not given:
    return None
  match = _CODE.fullmatch(_WHITESPACE.sub("", js_trim(given).upper()))
  if not match:
    return None
  body = match[2]
  if any(ch not in CODE_ALPHABET for ch in body):
    return None
  if match[1] is None and not re.search(r"[2-9]", body):
    return None
  return f"{CODE_PREFIX}{body}"


def looks_like_link_code(given: str | None) -> bool:
  return normalize_link_code(given) is not None


@dataclass(frozen=True, slots=True)
class MintedCode:
  code: str
  expires_at: str


async def mint_link_code(session: AsyncSession, user_id: UUID) -> MintedCode:
  """A fresh code for the settings panel. Minting burns the caller's earlier unused codes, so the code the panel shows is the only one
  that works, and is capped per TTL window: the route is an unbounded INSERT otherwise."""
  now = datetime.now(UTC)
  if await repository.count_link_codes(session, user_id, now - CODE_TTL) >= MAX_CODES_PER_TTL_WINDOW:
    raise LinkCodeRateLimitError()
  await repository.burn_link_codes(session, user_id, now)

  code = CODE_PREFIX + "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
  expires_at = now + CODE_TTL
  inserted = await repository.insert_link_code(session, user_id, hash_link_code(code), expires_at)
  if inserted.error:
    raise RuntimeError(f"Failed to mint link code: {inserted.error['message']}")
  return MintedCode(code=code, expires_at=iso_ms(expires_at))


async def consume_link_code(session: AsyncSession, raw_text: str) -> UUID | None | Transient:
  """Verify and consume a code from a chat message: the user it was minted for.

  None is a verdict about the code (unknown, expired, already used, or the claim race was lost), so the caller may say "bad code".
  'transient_error' is no verdict: the statement failed and the code is untouched and still valid, so the caller must not. Single use
  is enforced by the guarded UPDATE."""
  code = normalize_link_code(raw_text)
  if not code:
    return None
  found = await repository.find_link_code(session, hash_link_code(code))
  if found.error:
    return "transient_error"
  row = found.first
  now = datetime.now(UTC)
  if row is None or row["used_at"] is not None or row["expires_at"] < now:
    return None
  claimed = await repository.claim_link_code(session, row["id"], now)
  if claimed.error:
    return "transient_error"
  return row["user_id"] if claimed.first else None


@dataclass(frozen=True, slots=True)
class CreatedPhoneLink:
  link: PhoneLink
  conversation_id: UUID | None


async def create_phone_link(session: AsyncSession, *, user_id: UUID, phone: str, profile_name: str | None = None) -> CreatedPhoneLink:
  """Bind a verified phone to a user: revoke the active links in the way (the same phone bound elsewhere, or the user linking a new
  phone), then insert the link and its conversation. Revoked, not deleted, so the trail stays auditable."""
  phone_hash = hash_phone(phone)
  now = datetime.now(UTC)
  await repository.revoke_links_of_phone(session, phone_hash, now)
  await repository.revoke_links_of_user(session, user_id, now)

  inserted = await repository.insert_phone_link(
    session,
    {
      "user_id": user_id,
      "phone_hash": phone_hash,
      "phone_enc": encrypt_phone(phone),
      "phone_masked": mask_phone(phone),
      "wa_profile_name": js_slice(profile_name, 200) if profile_name is not None else None,
      "last_message_at": now,
    },
  )
  if inserted.error or inserted.first is None:
    raise RuntimeError(f"Failed to create phone link: {inserted.error['message'] if inserted.error else 'no row returned'}")
  link = PhoneLink.of(inserted.first)

  conversation = (
    await repository.insert_conversation(session, {"phone_link_id": link.id, "last_inbound_at": now, "service_window_expires_at": now + SERVICE_WINDOW})
  ).first
  return CreatedPhoneLink(link=link, conversation_id=conversation["id"] if conversation else None)


async def lookup_active_link(session: AsyncSession, phone_hash: str) -> PhoneLink | None | Transient:
  """The active link of a phone. None is a verdict about the phone, so the caller may run the unknown-sender path. 'transient_error'
  is no verdict: reading it as None would greet an already linked user with the onboarding text and invite a second link flow."""
  found = await repository.find_active_link(session, phone_hash)
  if found.error:
    # Nothing identifying: the phone hash is peppered and never appears here.
    log.warn("phone link lookup failed; reporting transient", {"code": found.error.get("code"), "error": found.error["message"]})
    return "transient_error"
  return PhoneLink.of(found.first) if found.first else None
