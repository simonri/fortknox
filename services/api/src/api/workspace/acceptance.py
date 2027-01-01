"""Where a person stands with the legal documents: which ones they still have to accept at the current version
(api.workspace.legal_documents), and their analytics choice (port of src/lib/legal/acceptance.ts). Read for the
acceptance prompt and the account settings.

Every write runs in a savepoint of its own, as each of Accounted's was a request of its own: a failure part-way keeps
what was recorded before it and leaves the caller's transaction usable.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Literal, TypedDict
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.common.logger import create_logger
from api.common.public_flags import is_self_hosted
from api.companies.permissions import is_company_member
from api.reconciliation.db import attempt, execute, one, rows
from api.workspace.legal_documents import ACCEPTED_DOCUMENTS, ACCEPTED_VERSIONS, LegalDocumentKey

log = create_logger("legal.acceptance")

# How the documents were accepted: one of the prompt's two buttons, or 'signup', creating an account on the register
# page, which says that doing so accepts them. 'signup' is written by the server only, never sent by a browser.
type AcceptanceMethod = Literal["accept_all", "accept_documents", "signup"]


class AcceptanceState(TypedDict):
  # Documents not accepted at their current version. Empty: nothing to ask.
  pending: list[LegalDocumentKey]
  # user_preferences.analytics_consent: None when never asked.
  analyticsConsent: bool | None


async def read_acceptance_state(session: AsyncSession, user_id: UUID) -> AcceptanceState:
  """A failed read answers "nothing pending": the prompt is a request, and a database hiccup must not put a wall in front
  of someone's books. The analytics read is its own query, so a failure there leaves analytics off, never on."""
  accepted, failure = await attempt(
    session,
    lambda: rows(
      session,
      "SELECT document_key, version FROM legal_acceptances WHERE user_id = :u AND document_key = ANY (CAST(:keys AS text[]))",
      {"u": user_id, "keys": list(ACCEPTED_DOCUMENTS)},
    ),
  )
  pending: list[LegalDocumentKey] = []
  if failure is not None:
    log.warn("acceptance read failed; not prompting", {"userId": str(user_id), "reason": pg_error_message(failure)})
  else:
    current = {(row["document_key"], row["version"]) for row in accepted or []}
    pending = [key for key, version in ACCEPTED_VERSIONS.items() if (key, version) not in current]

  prefs, _ = await attempt(session, lambda: one(session, "SELECT analytics_consent FROM user_preferences WHERE user_id = :u", {"u": user_id}))
  return {"pending": pending, "analyticsConsent": prefs["analytics_consent"] if prefs else None}


async def record_acceptances(
  session: AsyncSession, *, user_id: UUID, company_id: UUID | None, method: AcceptanceMethod, documents: Mapping[LegalDocumentKey, str]
) -> None:
  """Record the documents a person accepted. Idempotent: a version already accepted stays as first recorded, which is also
  all the append-only table allows. A failure part-way leaves the rest pending and the prompt asks again. Raises on a
  failed write."""
  if company_id is not None and not await is_company_member(session, company_id, user_id):
    # The insert policy's company half (user_company_ids(), which leaves out the invoicer role).
    raise RuntimeError('Failed to record legal acceptance: new row violates row-level security policy for table "legal_acceptances"')
  for key, version in documents.items():
    try:
      async with session.begin_nested():
        await execute(
          session,
          """INSERT INTO legal_acceptances (user_id, company_id, document_key, version, method) VALUES (:u, :c, :key, :version, :method)
             ON CONFLICT (user_id, document_key, version) DO NOTHING""",
          {"u": user_id, "c": company_id, "key": key, "version": version, "method": method},
        )
    except DBAPIError as e:
      raise RuntimeError(f"Failed to record legal acceptance: {pg_error_message(e)}") from e


async def store_analytics_consent(session: AsyncSession, user_id: UUID, granted: bool) -> None:
  """Store the person's analytics choice and when it was made. Raises on a failed write."""
  try:
    async with session.begin_nested():
      await execute(
        session,
        """INSERT INTO user_preferences (user_id, analytics_consent, analytics_consent_at) VALUES (:u, :granted, :at)
           ON CONFLICT (user_id) DO UPDATE
              SET analytics_consent = EXCLUDED.analytics_consent, analytics_consent_at = EXCLUDED.analytics_consent_at""",
        {"u": user_id, "granted": granted, "at": datetime.now(UTC)},
      )
  except DBAPIError as e:
    raise RuntimeError(f"Failed to store analytics consent: {pg_error_message(e)}") from e


async def record_signup_acceptances(session: AsyncSession, user_id: UUID) -> bool:
  """Record that a new account accepted every document at its current version by signing up (method 'signup', no company).
  Called by POST /auth/signup and the BankID signup completion once the account exists; the person has no session until
  the confirmation mail is clicked.

  Never raises: the account is already created, and a failed write must not turn a working signup into an error. The
  failure is logged at error level with the user id so it can be backfilled. Skipped on a self-hosted deployment, where
  the hosted service's terms are not the operator's. Returns whether the rows were written."""
  if is_self_hosted():
    return False
  try:
    await record_acceptances(session, user_id=user_id, company_id=None, method="signup", documents=ACCEPTED_VERSIONS)
    return True
  except Exception as e:
    documents = ",".join(f"{key}@{version}" for key, version in ACCEPTED_VERSIONS.items())
    log.error("signup acceptance not recorded", {"userId": str(user_id), "documents": documents, "reason": str(e)})  # noqa: TRY400
    return False
