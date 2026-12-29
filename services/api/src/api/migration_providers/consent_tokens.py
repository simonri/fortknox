"""The one door to provider_consent_tokens (accounted#58; port of src/lib/providers/consent-tokens.ts). The table holds
the tokens that open a customer's books at Fortnox, Visma, Bokio, Björn Lundén, Briox or WINT. access_token and
refresh_token are sealed at rest in the shared AES-GCM layout (api.common.aes_gcm) under PERSONNUMMER_ENCRYPTION_KEY,
the key the provider migration payloads are already sealed with, with its own KDF salt.

A stored token is either `pct1:<base64url>` (sealed) or a legacy plaintext value written before the seal. No provider
token contains a colon (JWTs, UUIDs and base64 never do), so the prefix tells them apart. Reads accept both, writes
always seal, and resolve_consent reseals a legacy row the first time it serves one; seal_legacy_consent_tokens (run by
the provider OAuth cleanup cron) seals the rows nobody reads.
"""

import base64
import hashlib
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Final, NotRequired, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import DbResult, attempt, db_message
from api.bookkeeping.rows import pg_row
from api.common.aes_gcm import open_aes_gcm, seal_aes_gcm
from api.common.execution_budget import query_in_execution_budget
from api.common.logger import create_logger
from api.salary.personnummer import _env_key

log = create_logger("providers/consent-tokens")

SEALED_PREFIX: Final = "pct1:"

type ConsentTokenRow = dict[str, Any]
"""A token row as stored, with access_token and refresh_token opened."""


@lru_cache(maxsize=1)
def _derive(secret: str) -> bytes:
  return hashlib.scrypt(secret.encode(), salt=b"accounted-provider-consent-tokens-v1", n=16384, r=8, p=1, dklen=32)


def _key() -> bytes:
  secret = _env_key()
  if not secret:
    raise RuntimeError("PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED")
  return _derive(secret)


def seal_consent_token(token: str) -> str:
  return SEALED_PREFIX + base64.urlsafe_b64encode(seal_aes_gcm(_key(), token)).decode().rstrip("=")


def open_consent_token(stored: str) -> str:
  """The token a stored value holds. A legacy plaintext value is returned as is."""
  if not stored.startswith(SEALED_PREFIX):
    return stored
  encoded = stored[len(SEALED_PREFIX) :]
  return open_aes_gcm(_key(), base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))


def _is_plaintext(stored: Any) -> bool:
  return isinstance(stored, str) and not stored.startswith(SEALED_PREFIX)


def _seal_columns(row: dict[str, Any]) -> dict[str, Any]:
  return {k: seal_consent_token(v) if k in ("access_token", "refresh_token") and isinstance(v, str) else v for k, v in row.items()}


def _open_columns(row: ConsentTokenRow) -> ConsentTokenRow:
  return {k: open_consent_token(v) if k in ("access_token", "refresh_token") and isinstance(v, str) else v for k, v in row.items()}


@dataclass(frozen=True, slots=True)
class ConsentTokensRead:
  tokens: ConsentTokenRow | None
  plaintext: bool
  """The stored row still holds a legacy unsealed token."""
  error: BaseException | None


async def read_consent_tokens(session: AsyncSession, consent_id: str) -> ConsentTokensRead:
  """The consent's token row with its tokens opened, or no row (also on a read error, which `error` carries)."""
  found = await query_in_execution_budget(
    attempt(session, "SELECT * FROM provider_consent_tokens WHERE consent_id = CAST(:id AS uuid) LIMIT 1", {"id": consent_id})
  )
  stored = pg_row(found.first) if found.error is None and found.first else None
  return ConsentTokensRead(
    tokens=_open_columns(stored) if stored else None,
    plaintext=stored is not None and (_is_plaintext(stored["access_token"]) or _is_plaintext(stored["refresh_token"])),
    error=found.error,
  )


class ConsentTokenInput(TypedDict):
  consent_id: str
  provider: str
  access_token: str
  refresh_token: NotRequired[str | None]
  token_expires_at: NotRequired[str | None]
  provider_company_id: NotRequired[str]


_CASTS = {"consent_id": "uuid", "credential_revision": "uuid", "token_expires_at": "timestamptz"}


def _placeholder(column: str) -> str:
  return f"CAST(CAST(:{column} AS text) AS {_CASTS[column]})" if column in _CASTS else f":{column}"


async def save_consent_tokens(session: AsyncSession, row: ConsentTokenInput) -> DbResult:
  """Store a consent's tokens, sealed (an upsert on consent_id: the columns given are the ones written)."""
  unknown = set(row) - set(ConsentTokenInput.__annotations__)
  if unknown:
    raise ValueError(f"unknown provider_consent_tokens columns: {sorted(unknown)}")
  sealed = _seal_columns(dict(row))
  updates = ", ".join(f"{column} = EXCLUDED.{column}" for column in sealed if column != "consent_id")
  return await attempt(
    session,
    f"INSERT INTO provider_consent_tokens ({', '.join(sealed)}) VALUES ({', '.join(_placeholder(c) for c in sealed)}) "
    + f"ON CONFLICT (consent_id) DO UPDATE SET {updates}",
    sealed,
  )


class ConsentTokenPatch(TypedDict):
  access_token: NotRequired[str]
  refresh_token: NotRequired[str | None]
  token_expires_at: NotRequired[str]


async def update_consent_tokens(
  session: AsyncSession, consent_id: str, patch: ConsentTokenPatch, *, credential_revision: str | None = None, token_expires_at: str | None = None
) -> DbResult:
  """An update of the consent's token row with any new token sealed, guarded on the `credential_revision` or the
  `token_expires_at` it replaces when given. Answers the updated row's consent_id and credential_revision, or no row
  when a guard did not hold."""
  sealed = _seal_columns({c: patch[c] for c in ConsentTokenPatch.__annotations__ if c in patch})  # type: ignore[literal-required]
  held = {c: v for c, v in (("credential_revision", credential_revision), ("token_expires_at", token_expires_at)) if v is not None}
  guards = "".join(f" AND {c} = CAST(CAST(:held_{c} AS text) AS {_CASTS[c]})" for c in held)
  return await attempt(
    session,
    f"UPDATE provider_consent_tokens SET {', '.join(f'{c} = {_placeholder(c)}' for c in sealed)} "
    + f"WHERE consent_id = CAST(CAST(:consent AS text) AS uuid){guards} RETURNING consent_id::text, credential_revision::text",
    {**sealed, "consent": consent_id, **{f"held_{c}": v for c, v in held.items()}},
  )


async def reseal_consent_tokens(session: AsyncSession, consent_id: str, tokens: ConsentTokenRow) -> str | None:
  """Seal a legacy plaintext row in place, guarded on its credential revision so a concurrent rotation is never
  overwritten. The revision trigger moves the revision because the stored bytes change; the result is the revision the
  row has afterwards, or the one it had when nothing was written. Best effort: a failure leaves the row as it was,
  readable, and is only logged."""
  stored_revision = tokens.get("credential_revision")
  revision = str(stored_revision) if stored_revision else None
  if not revision or not isinstance(tokens.get("access_token"), str):
    return revision
  try:
    patch: ConsentTokenPatch = {"access_token": tokens["access_token"]}
    if isinstance(tokens.get("refresh_token"), str):
      patch["refresh_token"] = tokens["refresh_token"]
    updated = await query_in_execution_budget(update_consent_tokens(session, consent_id, patch, credential_revision=revision))
    if updated.error is not None:
      raise RuntimeError(db_message(updated.error))
    return updated.first["credential_revision"] if updated.first else revision
  except Exception as err:
    log.warn("provider consent tokens left unsealed; the next read retries", {"consentId": consent_id, "reason": str(err)})
    return revision


LEGACY_SEAL_BATCH: Final = 100
"""Legacy rows sealed per run: about 100 guarded updates, a few seconds."""


@dataclass(frozen=True, slots=True)
class LegacySeal:
  found: int
  """How many legacy rows this run saw (at most the limit)."""
  sealed: int


async def seal_legacy_consent_tokens(session: AsyncSession, limit: int = LEGACY_SEAL_BATCH) -> LegacySeal:
  """Seal up to `limit` rows still holding a plaintext token, the rows written before accounted#58 that no read or
  refresh has touched since. Each write is guarded on the row's credential revision, so a refresh or reconnect landing
  in between is never overwritten; that row is found again next run. Idempotent. Counts only, never a token."""
  rows: dict[str, ConsentTokenRow] = {}
  for column in ("access_token", "refresh_token"):
    found = await attempt(
      session,
      "SELECT consent_id::text, access_token, refresh_token, credential_revision::text FROM provider_consent_tokens "
      + f"WHERE {column} NOT LIKE :sealed LIMIT :limit",
      {"sealed": f"{SEALED_PREFIX}%", "limit": limit},
    )
    if found.error is not None:
      raise RuntimeError(f"legacy provider tokens could not be read: {db_message(found.error)}")
    for row in found.rows:
      if len(rows) < limit:
        rows[row["consent_id"]] = row
  if not rows:
    return LegacySeal(0, 0)
  if not _env_key():
    log.warn("provider consent tokens left unsealed: PERSONNUMMER_ENCRYPTION_KEY is not configured", {"found": len(rows)})
    return LegacySeal(len(rows), 0)

  sealed = 0
  for consent_id, stored in rows.items():
    try:
      tokens = _open_columns(stored)
    except Exception:
      log.warn("provider consent token row could not be opened; left as is", {"consentId": consent_id})
      continue
    revision = await reseal_consent_tokens(session, consent_id, tokens)
    if revision is not None and revision != stored["credential_revision"]:
      sealed += 1
  return LegacySeal(len(rows), sealed)
