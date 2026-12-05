"""The single-revocation claim on a shared bank consent: the port of the `claim_bank_session_revocation` and
`finish_bank_session_revocation` RPCs (db_objects: auth, python_service).

A provider session is namespaced by its aggregator (`bank_session_namespace`: 'enablebanking', or 'openpayments' for
Open Payments); only the connections of the same namespace hold it. An Enable Banking session can be attached to bank
connections in several companies. Revoking it at the provider (a DELETE over HTTP) is only safe once no live connection holds it, and only once: the claim takes the session's
advisory lock (`lock_bank_provider_session`, kept SQL), refuses while any non-revoked connection holds the session,
and leaves a `bank_session_revocations` marker with a two-minute lease and a fresh completion token. The kept trigger
`guard_bank_provider_session_claim` takes the same lock on every attachment and refuses one once a marker exists
(`PT409 BANK_SESSION_REVOCATION_STARTED`), so a new sharer cannot attach between the last-holder check and the
provider call. The caller commits the claim before the HTTP call and finishes it with the token afterwards
(banking's port of src/extensions/general/enable-banking/lib/session-revocation.ts).

Like the RPCs, both run in the caller's transaction, and the times come from the database's clock_timestamp().
"""

from typing import Any, Literal, TypedDict

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

PROVIDER = "enablebanking"  # Enable Banking's namespace, the one the shared-consent revocation claims
# The provider-session namespaces (bank_session_namespace): one per aggregator.
PROVIDERS = ("enablebanking", "openpayments")


class BankSessionRevocationError(Exception):
  """One of the RPCs' own `RAISE EXCEPTION ... USING ERRCODE`: the message and its SQLSTATE. (The advisory lock's
  `PT409 BANK_SESSION_BUSY` comes from the kept SQL helper and surfaces as the driver's DBAPIError.)"""

  def __init__(self, message: str, sqlstate: str) -> None:
    super().__init__(message)
    self.sqlstate = sqlstate


class Claimed(TypedDict):
  claimed: Literal[True]
  token: str


class NotClaimed(TypedDict):
  claimed: Literal[False]
  reason: Literal["shared", "already-revoked", "in-progress"]


def _require_provider(provider: str | None) -> None:
  if provider not in PROVIDERS:
    raise BankSessionRevocationError("BANK_SESSION_PROVIDER_INVALID", "22023")


async def claim_bank_session_revocation(session: AsyncSession, provider: str, session_id: str) -> Claimed | NotClaimed:
  """Claim the provider-side revocation of `session_id`: `{claimed: false, reason}` while a live connection still
  holds it ('shared'), once it was revoked ('already-revoked') or while another claim's lease runs ('in-progress');
  else `{claimed: true, token}`, a new token per claim (a retry after a failure or an expired lease counts an attempt)."""
  _require_provider(provider)
  await session.execute(text("SELECT lock_bank_provider_session(:p, :s)"), {"p": provider, "s": session_id})
  shared = (
    await session.execute(
      text(
        "SELECT EXISTS (SELECT 1 FROM bank_connections WHERE session_id = :s AND status <> 'revoked'"
        " AND bank_session_namespace(aggregator) = :p)"
      ),
      {"s": session_id, "p": provider},
    )
  ).scalar_one()
  if shared:
    return {"claimed": False, "reason": "shared"}

  row: Any = (
    await session.execute(
      text("""
        SELECT outcome, lease_until > clock_timestamp() AS leased
          FROM bank_session_revocations
         WHERE provider = :p AND session_id = :s
           FOR UPDATE
      """),
      {"p": provider, "s": session_id},
    )
  ).first()
  if row is not None and row.outcome == "succeeded":
    return {"claimed": False, "reason": "already-revoked"}
  if row is not None and row.outcome == "pending" and row.leased:
    return {"claimed": False, "reason": "in-progress"}

  token = (
    await session.execute(
      text("""
        INSERT INTO bank_session_revocations (provider, session_id, outcome, claim_token, lease_until, attempts)
        VALUES (:p, :s, 'pending', gen_random_uuid(), clock_timestamp() + interval '2 minutes', 1)
        ON CONFLICT (provider, session_id) DO UPDATE SET outcome = 'pending', claim_token = EXCLUDED.claim_token,
          lease_until = EXCLUDED.lease_until, attempts = bank_session_revocations.attempts + 1, completed_at = NULL
        RETURNING claim_token
      """),
      {"p": provider, "s": session_id},
    )
  ).scalar_one()
  return {"claimed": True, "token": str(token)}


async def finish_bank_session_revocation(session: AsyncSession, provider: str, session_id: str, claim_token: str, succeeded: bool | None) -> bool:
  """Record the outcome of the claim holding `claim_token`. False when that claim is no longer the pending one (a
  retry took over, or it was already finished)."""
  _require_provider(provider)
  if succeeded is None:
    raise BankSessionRevocationError("BANK_SESSION_OUTCOME_REQUIRED", "22023")
  await session.execute(text("SELECT lock_bank_provider_session(:p, :s)"), {"p": provider, "s": session_id})
  updated = await session.execute(
    text("""
      UPDATE bank_session_revocations
         SET outcome = CASE WHEN :ok THEN 'succeeded' ELSE 'failed' END,
             completed_at = clock_timestamp(), lease_until = clock_timestamp()
       WHERE provider = :p AND session_id = :s AND claim_token = CAST(:t AS uuid) AND outcome = 'pending'
       RETURNING 1
    """),
    {"ok": succeeded, "p": provider, "s": session_id, "t": claim_token},
  )
  return updated.first() is not None
