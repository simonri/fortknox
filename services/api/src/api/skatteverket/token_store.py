"""Encrypted storage of Skatteverket OAuth tokens (src/extensions/general/skatteverket/lib/token-store.ts): AES-256-GCM
under a key of its own, one row per (user, company).

Every write goes out at once, as the TS's service client autocommitted: Skatteverket rotates the refresh token on use, so
a refreshed token lost to a caller's later rollback is a dead connection. The callers keep the ownership rule: connecting
and disconnecting act on the signed-in user's row, and a read writes back only to the token owner's row it was resolved
on (find_company_token_user in resolve_auth.py)."""

import base64
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.common.aes_gcm import open_aes_gcm, seal_aes_gcm, sha256_key
from api.common.logger import create_logger
from api.settings import settings
from api.skatteverket.auth_error import SkatteverketAuthError, StoredTokenVersion, TokenRow

log = create_logger("skatteverket-token-store")


async def keep_written(session: AsyncSession) -> None:
  """Commit what must outlast the caller: Accounted's service client autocommitted each write."""
  if not session.in_nested_transaction():
    await session.commit()


async def written[T](session: AsyncSession, write: Callable[[], Awaitable[T]]) -> T:
  """One autocommitted write: undone alone when it fails, kept when it does not."""
  async with session.begin_nested():
    result = await write()
  await keep_written(session)
  return result


async def usable_again(session: AsyncSession) -> None:
  """After a failure one company's work raised: end a transaction the database has aborted, so the next company's can run."""
  try:
    async with session.begin_nested():
      await session.execute(text("SELECT 1"))
  except DBAPIError:
    await session.rollback()


@dataclass(frozen=True, slots=True)
class SkatteverketTokens:
  access_token: str
  refresh_token: str | None
  # Epoch milliseconds.
  expires_at: int
  refresh_count: int
  scope: str


@dataclass(frozen=True, slots=True)
class StoredSkatteverketTokens(SkatteverketTokens):
  """Tokens as stored: decrypted, with the row they were read from. `stored_at` (epoch ms) is when their tokens were
  issued, give or take the store."""

  row_id: str
  stored_at: int

  @property
  def version(self) -> StoredTokenVersion:
    return StoredTokenVersion(self.row_id, self.refresh_count)


def _encryption_key() -> bytes:
  if not settings.SKATTEVERKET_TOKEN_ENCRYPTION_KEY:
    raise RuntimeError("SKATTEVERKET_TOKEN_ENCRYPTION_KEY is required")
  return sha256_key(settings.SKATTEVERKET_TOKEN_ENCRYPTION_KEY)


def encrypt_token(plaintext: str) -> str:
  return base64.urlsafe_b64encode(seal_aes_gcm(_encryption_key(), plaintext)).decode().rstrip("=")


def decrypt_token(ciphertext: str) -> str:
  return open_aes_gcm(_encryption_key(), base64.urlsafe_b64decode(ciphertext + "=" * (-len(ciphertext) % 4)))


def epoch_ms(value: datetime) -> int:
  return round(value.timestamp() * 1000)


async def store_tokens(session: AsyncSession, user_id: UUID | str, tokens: SkatteverketTokens, company_id: UUID | str) -> str:
  """Store (replace) the tokens of a user and company, and answer the new row's id: every store makes a new row, so the id
  names this stored token."""
  row_id = str(uuid4())
  values = {
    "id": row_id,
    "u": str(user_id),
    "c": str(company_id),
    "access": encrypt_token(tokens.access_token),
    "refresh": encrypt_token(tokens.refresh_token) if tokens.refresh_token else None,
    "expires": datetime.fromtimestamp(tokens.expires_at / 1000, UTC),
    "count": tokens.refresh_count,
    "scope": tokens.scope,
  }

  async def write() -> None:
    try:
      await session.execute(text("DELETE FROM skatteverket_tokens WHERE user_id = :u AND company_id = :c"), {"u": values["u"], "c": values["c"]})
    except DBAPIError as e:
      raise RuntimeError(f"Failed to clear existing tokens: {pg_error_message(e)}") from e
    try:
      await session.execute(
        text("""
          INSERT INTO skatteverket_tokens (id, user_id, company_id, access_token, refresh_token, expires_at, refresh_count, scope)
          VALUES (:id, :u, :c, :access, :refresh, :expires, :count, :scope)
        """),
        values,
      )
    except DBAPIError as e:
      raise RuntimeError(f"Failed to store tokens: {pg_error_message(e)}") from e

  await written(session, write)
  return row_id


async def get_tokens(session: AsyncSession, user_id: UUID | str, company_id: UUID | str) -> StoredSkatteverketTokens | None:
  """The stored tokens, decrypted, or None when there are none (or the read fails). Tokens that cannot be decrypted (a
  rotated key, a row tampered with) raise TOKEN_CORRUPTED naming that row: the user must reconnect."""
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text("""
              SELECT id, access_token, refresh_token, expires_at, refresh_count, scope, created_at
              FROM skatteverket_tokens WHERE user_id = :u AND company_id = :c
            """),
            {"u": str(user_id), "c": str(company_id)},
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError:
    return None
  if row is None:
    return None
  try:
    return StoredSkatteverketTokens(
      access_token=decrypt_token(row["access_token"]),
      refresh_token=decrypt_token(row["refresh_token"]) if row["refresh_token"] else None,
      expires_at=epoch_ms(row["expires_at"]),
      refresh_count=row["refresh_count"],
      scope=row["scope"],
      row_id=str(row["id"]),
      stored_at=epoch_ms(row["created_at"]),
    )
  except Exception as err:
    log.error("decryption failed for stored tokens", {"userId": str(user_id), "companyId": str(company_id), "error": str(err) or type(err).__name__})  # noqa: TRY400 - the TS log.error
    corrupted = SkatteverketAuthError("Tokens kunde inte läsas. Anslut igen med BankID.", "TOKEN_CORRUPTED")
    corrupted.token_row = TokenRow(str(user_id), StoredTokenVersion(str(row["id"]), row["refresh_count"]))
    raise corrupted from err


async def delete_tokens(session: AsyncSession, user_id: UUID | str, company_id: UUID | str, only_row_id: str | None = None) -> None:
  """Delete stored tokens (disconnect). `only_row_id` deletes that stored token and nothing stored after it. A failed
  delete raises: the token is still there, and the caller must not report it gone."""

  async def write() -> None:
    await session.execute(
      text("DELETE FROM skatteverket_tokens WHERE user_id = :u AND company_id = :c AND (CAST(:id AS uuid) IS NULL OR id = CAST(:id AS uuid))"),
      {"u": str(user_id), "c": str(company_id), "id": only_row_id},
    )

  try:
    await written(session, write)
  except DBAPIError as e:
    raise RuntimeError(f"Failed to delete Skatteverket tokens: {pg_error_message(e)}") from e


RECONSENT_ERROR_CODES = ("SESSION_EXPIRED", "REFRESH_EXHAUSTED", "MISSING_SCOPE", "TOKEN_CORRUPTED")
"""Terminal codes: the stored token never recovers on its own, only a fresh BankID consent fixes it."""


async def mark_needs_reconsent(
  session: AsyncSession, user_id: UUID | str, company_id: UUID | str, error_code: str, decided_on: StoredTokenVersion | None = None
) -> None:
  """Flag a connection as needing a new consent, so the crons stop retrying it and the UI can ask. Best effort: it must
  never mask the original auth error. `decided_on` makes it a compare-and-set on the stored token the verdict was reached
  on: a row replaced meanwhile (a refresh race won by another process, a new consent) is a live connection and is left
  alone."""

  async def write() -> None:
    await session.execute(
      text("""
        UPDATE skatteverket_tokens SET status = 'needs_reconsent', last_error_code = :code, last_error_at = :now
        WHERE user_id = :u AND company_id = :c
          AND (CAST(:id AS uuid) IS NULL OR (id = CAST(:id AS uuid) AND refresh_count = CAST(:count AS integer)))
      """),
      {
        "code": error_code,
        "now": datetime.now(UTC),
        "u": str(user_id),
        "c": str(company_id),
        "id": decided_on.row_id if decided_on else None,
        "count": decided_on.refresh_count if decided_on else None,
      },
    )

  try:
    await written(session, write)
  except DBAPIError as e:
    log.warn("failed to mark token row needs_reconsent", {"userId": str(user_id), "errorCode": error_code, "error": pg_error_message(e)})


async def get_token_health(session: AsyncSession, user_id: UUID | str, company_id: UUID | str) -> dict[str, Any] | None:
  """The stored health of a user's token row (status, last_error_code, last_error_at); None when not connected."""
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text("SELECT status, last_error_code, last_error_at FROM skatteverket_tokens WHERE user_id = :u AND company_id = :c"),
            {"u": str(user_id), "c": str(company_id)},
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError:
    return None
  return dict(row) if row else None
