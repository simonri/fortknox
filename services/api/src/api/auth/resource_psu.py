"""The PSU-ID a bank resource was created with, kept so every later call to the same resource sends it again (port of
src/lib/auth/resource-psu.ts).

Open Payments (written answer, 2026-10-14): when a consent or a payment was created with a personnummer as PSU-ID,
several banks require the same PSU-ID on every later call to it (accounts, transactions and balances under the
consent, a payment's status in a decoupled flow, a cancel). The number on file for the connection's owner is not that
number when an e-mail-login person typed theirs, or when a firmatecknare signed through a link; a payment status read
had none at all.

- bank_connection_psus: the number an Open Payments connection's current consent was created with, upserted whenever
  a consent is created for the row.
- payment_batch_psus: the number a signing's payments were created with, and the IP address the signing was started
  from (psu_ip_address): the unattended status reads and cancels send it again, because some banks
  (Länsförsäkringar, SEB) refuse a payment status read without a PSU-IP-Address. Kept only while a payment of the
  signing is at the bank: the status sync clears it after.

Encrypted with the BankID key as payment_signers holds it. Nothing here ever logs a personnummer: a stored value that
cannot be read or decrypted is one warn line without it, and the caller falls back to what it did before (the number
on file, or none).

Fortknox: each PostgREST call was its own transaction, so a refused one cost nothing else. Here every statement runs
in a savepoint of the caller's transaction, so a best-effort read or write that fails leaves the caller's work intact.
"""

import ipaddress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.bankid import decrypt_stored_personal_number, encrypt_personal_number_for_storage
from api.auth.bankid_signer import normalize_signer_personal_number
from api.common.js_error import database_error_fields

type ConnectionPsuSource = Literal["typed", "on_file", "signatory_link"]
"""Where a connection's number came from when its consent was created. on_file: the person's BankID login or
remembered number, or the owner's personnummer that is an enskild firma's organisationsnummer."""


@dataclass(frozen=True, slots=True)
class StoredConnectionPsu:
  personal_number: str
  source: ConnectionPsuSource


@dataclass(frozen=True, slots=True)
class StoredBatchSigner:
  """What a signing's payments were created with: the PSU-ID and the IP address of the person who started it, each
  None when none is kept."""

  psu_id: str | None
  ip_address: str | None


log = structlog.get_logger("resource-psu")

_SOURCES: frozenset[str] = frozenset(("typed", "on_file", "signatory_link"))

_NO_SIGNER = StoredBatchSigner(None, None)


def signer_ip_address(value: object) -> str | None:
  """The signer's IP address as it may be kept and sent to a bank again (PSU-IP-Address): a plain IPv4 or IPv6
  address, without a zone index (never a client's public address, and the inet column refuses it). Anything else is
  None: never stored, never sent, never guessed."""
  if not isinstance(value, str):
    return None
  trimmed = value.strip()
  if not trimmed or "%" in trimmed:
    return None
  try:
    ipaddress.ip_address(trimmed)
  except ValueError:
    return None
  return trimmed


def _inet_text(value: object) -> object:
  """An inet column as PostgREST sent it (the type's output form: no /32 or /128 on a host address). asyncpg hands
  back an ipaddress object whose str() is that form."""
  if isinstance(value, ipaddress.IPv4Address | ipaddress.IPv6Address | ipaddress.IPv4Interface | ipaddress.IPv6Interface | ipaddress.IPv4Network | ipaddress.IPv6Network):
    return str(value)
  return value


def _code_of(error: BaseException) -> str | None:
  fields = database_error_fields(error)
  code = fields["code"] if fields else getattr(error, "code", None)
  return code if isinstance(code, str) else None


def _is_missing_column(error: BaseException) -> bool:
  """A column the database does not have yet (the minutes between deploy and migration): 42703 on a read."""
  return _code_of(error) in ("42703", "PGRST204")


def _message_of(error: BaseException) -> str:
  """A database error's own message (never a value from the row)."""
  fields = database_error_fields(error)
  message = fields["message"] if fields else getattr(error, "message", None)
  return message if isinstance(message, str) else "unknown"


def _decrypted(stored: object, what: Literal["connection", "batch"], record_id: str) -> str | None:
  if not isinstance(stored, str) or len(stored) == 0:
    return None
  try:
    number = normalize_signer_personal_number(decrypt_stored_personal_number(stored))
    if number:
      return number
  except Exception:  # noqa: S110 - falls through to the warn line below
    pass
  key = "connectionId" if what == "connection" else "batchId"
  log.warning("stored PSU-ID could not be decrypted; falling back", **{key: record_id})
  return None


async def _one(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
  async with session.begin_nested():
    row = (await session.execute(text(sql), params)).mappings().first()
  return dict(row) if row else None


async def _write(session: AsyncSession, sql: str, params: dict[str, Any]) -> None:
  async with session.begin_nested():
    await session.execute(text(sql), params)


async def stored_connection_psu(session: AsyncSession, connection_id: UUID | str) -> StoredConnectionPsu | None:
  """The number the connection's consent was created with, or None when none is stored (or it cannot be read)."""
  try:
    row = await _one(session, "SELECT psu_id_enc, source FROM bank_connection_psus WHERE connection_id = :id", {"id": connection_id})
    if not row:
      return None
    personal_number = _decrypted(row.get("psu_id_enc"), "connection", str(connection_id))
    if not personal_number:
      return None
    source = row.get("source")
    return StoredConnectionPsu(personal_number, source if isinstance(source, str) and source in _SOURCES else "typed")  # type: ignore[arg-type]
  except Exception as e:
    log.warning("stored PSU-ID could not be read; falling back", connectionId=str(connection_id), message=_message_of(e))
    return None


async def remember_connection_psu(
  session: AsyncSession, *, connection_id: UUID | str, company_id: UUID | str, personal_number: str | None, source: ConnectionPsuSource
) -> None:
  """Keep the number a consent for the connection was just created with. A new consent for the same row (a restart
  that had to create one, Svea's second consent) overwrites. Best effort: a failed write leaves the later calls on the
  number on file, as before, and never fails the consent."""
  normalized = normalize_signer_personal_number(personal_number)
  if not normalized:
    return
  try:
    await _write(
      session,
      """
        INSERT INTO bank_connection_psus (connection_id, company_id, psu_id_enc, source, updated_at)
        VALUES (:connection_id, :company_id, :psu_id_enc, :source, :updated_at)
        ON CONFLICT (connection_id) DO UPDATE
          SET company_id = EXCLUDED.company_id, psu_id_enc = EXCLUDED.psu_id_enc, source = EXCLUDED.source, updated_at = EXCLUDED.updated_at
      """,
      {
        "connection_id": connection_id,
        "company_id": company_id,
        "psu_id_enc": encrypt_personal_number_for_storage(normalized),
        "source": source,
        "updated_at": datetime.now(UTC),
      },
    )
  except Exception as e:
    log.warning("PSU-ID of a bank consent not stored", connectionId=str(connection_id), message=_message_of(e))


async def stored_batch_psu(session: AsyncSession, batch_id: UUID | str) -> str | None:
  """The number the signing's payments were created with, or None when none is stored (or it cannot be read)."""
  try:
    row = await _one(session, "SELECT psu_id_enc FROM payment_batch_psus WHERE batch_id = :id", {"id": batch_id})
    return _decrypted(row.get("psu_id_enc"), "batch", str(batch_id)) if row else None
  except Exception as e:
    log.warning("stored PSU-ID could not be read; falling back", batchId=str(batch_id), message=_message_of(e))
    return None


async def stored_batch_signer(session: AsyncSession, batch_id: UUID | str) -> StoredBatchSigner:
  """The PSU-ID and the IP address a signing's payments were created with, for a call no person is present for (the
  status sync, an agent's cancel). Before the column exists the PSU-ID is read alone, as before."""
  try:
    try:
      row = await _one(session, "SELECT psu_id_enc, psu_ip_address FROM payment_batch_psus WHERE batch_id = :id", {"id": batch_id})
    except Exception as e:
      if _is_missing_column(e):
        return StoredBatchSigner(await stored_batch_psu(session, batch_id), None)
      raise
    if not row:
      return _NO_SIGNER
    return StoredBatchSigner(_decrypted(row.get("psu_id_enc"), "batch", str(batch_id)), signer_ip_address(_inet_text(row.get("psu_ip_address"))))
  except Exception as e:
    log.warning("stored PSU-ID could not be read; falling back", batchId=str(batch_id), message=_message_of(e))
    return _NO_SIGNER


_UPSERT_BATCH_WITH_IP = """
  INSERT INTO payment_batch_psus (batch_id, company_id, psu_id_enc, psu_ip_address)
  VALUES (:batch_id, :company_id, :psu_id_enc, CAST(:psu_ip_address AS inet))
  ON CONFLICT (batch_id) DO UPDATE
    SET company_id = EXCLUDED.company_id, psu_id_enc = EXCLUDED.psu_id_enc, psu_ip_address = EXCLUDED.psu_ip_address
"""

_UPSERT_BATCH = """
  INSERT INTO payment_batch_psus (batch_id, company_id, psu_id_enc)
  VALUES (:batch_id, :company_id, :psu_id_enc)
  ON CONFLICT (batch_id) DO UPDATE SET company_id = EXCLUDED.company_id, psu_id_enc = EXCLUDED.psu_id_enc
"""


async def remember_batch_psu(
  session: AsyncSession, *, batch_id: UUID | str, company_id: UUID | str, personal_number: str | None, ip_address: str | None = None
) -> None:
  """Keep the number a signing's payments were created with, and the IP address the signing was started from when it
  is one (signer_ip_address). Best effort, like remember_connection_psu. The PSU-ID is what the bank requires: a write
  the database refuses with the address (the column not there yet, between deploy and migration) is made again
  without it. No address leaves one kept earlier for the same signing as it was."""
  normalized = normalize_signer_personal_number(personal_number)
  if not normalized:
    return
  psu_id_enc = encrypt_personal_number_for_storage(normalized)
  ip = signer_ip_address(ip_address)
  params = {"batch_id": batch_id, "company_id": company_id, "psu_id_enc": psu_id_enc}
  try:
    if ip:
      try:
        await _write(session, _UPSERT_BATCH_WITH_IP, {**params, "psu_ip_address": ip})
        return
      except Exception as e:
        # The code only: a refusal's message may quote the value.
        log.warning("IP address of a payment signing not stored; keeping the PSU-ID alone", batchId=str(batch_id), code=_code_of(e) or "unknown")
    await _write(session, _UPSERT_BATCH, params)
  except Exception as e:
    log.warning("PSU-ID of a payment signing not stored", batchId=str(batch_id), message=_message_of(e))
