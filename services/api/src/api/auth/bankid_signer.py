"""The person who signs at a bank with BankID (port of src/lib/auth/bankid-signer.ts): a payment today, and the bank
consents of the connection layer when they land.

The bank needs the signer's personnummer to know whose BankID to expect. It comes from the person's own BankID login
(bankid_identities) when they have one, else from the number they typed once and the bank accepted (payment_signers,
remembered after the first successful signing start), else from what they type now. It is never stored on an order or
a connection, and never logged.

Accounted read through the service client; Fortknox reads on the caller's session, each read in a savepoint so a
failed one (answered as "nothing on file", as the TS did) leaves the request's transaction usable.
"""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.bankid import decrypt_stored_personal_number, encrypt_personal_number_for_storage
from api.salary.personnummer import expand_personnummer_to_12, validate_personnummer


def normalize_signer_personal_number(raw: str | None) -> str | None:
  """A personnummer as the 12 digits (YYYYMMDDNNNN) a bank expects, or None when it is not a valid one."""
  if not raw:
    return None
  full = expand_personnummer_to_12(raw)
  return full if full and validate_personnummer(full)["valid"] else None


async def _stored_number(session: AsyncSession, table: str, user_id: UUID) -> str | None:
  try:
    async with session.begin_nested():
      stored = (await session.execute(text(f"SELECT personal_number_enc FROM {table} WHERE user_id = :u"), {"u": user_id})).scalar_one_or_none()
    if not stored:
      return None
    return normalize_signer_personal_number(decrypt_stored_personal_number(stored))
  except Exception:
    return None


async def _has_row(session: AsyncSession, table: str, user_id: UUID) -> bool:
  try:
    async with session.begin_nested():
      return (await session.execute(text(f"SELECT 1 FROM {table} WHERE user_id = :u"), {"u": user_id})).first() is not None
  except Exception:
    return False


async def signer_personal_number_from_bankid_login(session: AsyncSession, user_id: UUID) -> str | None:
  """The personnummer from the person's BankID login, or None when they have none."""
  return await _stored_number(session, "bankid_identities", user_id)


async def remembered_signer_personal_number(session: AsyncSession, user_id: UUID) -> str | None:
  """The personnummer the person signed with before and the bank accepted, or None."""
  return await _stored_number(session, "payment_signers", user_id)


async def signer_personal_number_on_file(session: AsyncSession, user_id: UUID) -> str | None:
  """The signer's personnummer on file: the BankID login first, else the remembered one."""
  return await signer_personal_number_from_bankid_login(session, user_id) or await remembered_signer_personal_number(session, user_id)


async def has_bankid_login(session: AsyncSession, user_id: UUID) -> bool:
  """Whether the person has a BankID login on file."""
  return await _has_row(session, "bankid_identities", user_id)


async def has_signer_on_file(session: AsyncSession, user_id: UUID) -> bool:
  """Whether a signer's personnummer is on file (login or remembered), so signing needs no typed one."""
  return await has_bankid_login(session, user_id) or await _has_row(session, "payment_signers", user_id)


async def remember_signer_personal_number(session: AsyncSession, user_id: UUID, personal_number: str) -> None:
  """Remember the number the person typed, once the bank accepted a signing start with it: the next payment asks for
  nothing. Encrypted like the BankID login. Raises on a failed write."""
  normalized = normalize_signer_personal_number(personal_number)
  if not normalized:
    return
  await session.execute(
    text(
      "INSERT INTO payment_signers (user_id, personal_number_enc, updated_at) VALUES (:u, :enc, now()) "
      + "ON CONFLICT (user_id) DO UPDATE SET personal_number_enc = EXCLUDED.personal_number_enc, updated_at = EXCLUDED.updated_at"
    ),
    {"u": user_id, "enc": encrypt_personal_number_for_storage(normalized)},
  )
