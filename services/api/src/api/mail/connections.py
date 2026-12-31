"""Reading and maintaining mailbox grants (port of src/extensions/general/mail/lib/connections.ts). Every read and write
names the company or the row (api.mail.connections_repository); nothing here answers a browser with a token."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.google_revoke import GoogleRevocationOutcome, revoke_google_token
from api.common.js_error import error_name
from api.common.logger import create_logger
from api.mail import connections_repository as repository
from api.mail import google_oauth
from api.mail.google_oauth import MailTokenRefreshError, lacks_gmail_scope
from api.mail.token_crypto import MailTokenKeyError, decrypt_token, encrypt_token, should_reseal

log = create_logger("mail-connections")

# The error code of a grant that cannot read Gmail: a person unticked the Gmail box on Google's consent screen. Only
# reconnecting, with the box left ticked, heals it. Also the `?mail=` code the OAuth callback answers with.
SCOPE_MISSING: Final = "scope_missing"

type MailProvider = Literal["gmail", "microsoft"]

# What happened at the provider when our copy of a grant was destroyed. Recorded in the audit entry, so it names an outcome
# and never a token.
#   revoked, already_invalid, failed   Google's answer (GoogleRevocationOutcome)
#   shared    not asked: another active connection reads the same mailbox, and ending the app's access to that account would
#             end that one too
#   no_token  nothing stored to revoke with
type GrantRevocation = GoogleRevocationOutcome | Literal["shared", "no_token"]


@dataclass(frozen=True, slots=True)
class MailConnectionRow:
  id: UUID
  company_id: UUID
  provider: MailProvider
  email_address: str
  encrypted_refresh_token: str
  encrypted_access_token: str | None
  access_token_expires_at: datetime | None
  scope_label: str | None
  status: str


@dataclass(frozen=True, slots=True)
class StoredGrant:
  """As much of a stored grant as revoking it needs."""

  id: UUID
  provider: str
  email_address: str
  encrypted_refresh_token: str


@dataclass(frozen=True, slots=True)
class ConnectionOwner:
  # None once that person's account has been erased.
  connected_by: UUID | None


def _grant_lacks_mail_scope(provider: str, scopes: Sequence[str] | None) -> bool:
  return provider == "gmail" and lacks_gmail_scope(scopes)


async def list_connections(session: AsyncSession, company_id: UUID | str) -> list[dict[str, Any]]:
  """The company's mailboxes as a browser may see them: never tokens, nor the scope list.

  A grant without the Gmail scope is shown as what it is, needing a reconnect, even before a search has parked it. Derived here
  and never written: a GET changes nothing, and the next search makes the row say the same thing (list_active_connections)."""
  summaries = []
  for row in (await repository.read_summaries(session, company_id)).rows:
    scope_missing = row["status"] == "active" and _grant_lacks_mail_scope(row["provider"], row["scopes"])
    summaries.append(
      {
        "id": row["id"],
        "provider": row["provider"],
        "emailAddress": row["email_address"],
        "scopeLabel": row["scope_label"],
        "status": "needs_reconsent" if scope_missing else row["status"],
        "lastSearchedAt": row["last_searched_at"],
        "lastErrorCode": SCOPE_MISSING if scope_missing else row["last_error_code"],
      }
    )
  return summaries


async def list_active_connections(session: AsyncSession, company_id: UUID | str) -> list[MailConnectionRow]:
  """The connections a search may use.

  A row can be `active` and still unable to read mail: while the consent request also asked for `openid email`, a person could
  untick Gmail and approve the rest, and that grant was saved (the callback now refuses one). Searching it fails on every press
  with a refusal that looks like a Gmail outage. So such a row is parked here as needs_reconsent with `scope_missing`, and left
  out, exactly like a grant Google has revoked. The write only lands on the row as it was read (updated_at), so a person
  reconnecting at that moment is never parked by a stale read."""
  usable: list[MailConnectionRow] = []
  for row in (await repository.read_active(session, company_id)).rows:
    if not _grant_lacks_mail_scope(row["provider"], row["scopes"]):
      usable.append(MailConnectionRow(**{field: row[field] for field in MailConnectionRow.__slots__}))
      continue
    await _mark_needs_reconsent(session, row["id"], SCOPE_MISSING, row["updated_at"])
    log.info("parked a mailbox whose grant cannot read Gmail", {"connectionId": str(row["id"]), "companyId": str(company_id)})
  return usable


async def save_connection(
  session: AsyncSession,
  *,
  company_id: UUID,
  user_id: UUID,
  provider: MailProvider,
  email_address: str,
  refresh_token: str,
  access_token: str,
  expires_at: datetime,
  scopes: list[str],
) -> None:
  """Upsert on (company, provider, address), so reconnecting the same mailbox refreshes the grant instead of creating a twin
  that gets searched twice.

  Every save is audited, a first connect and a re-grant alike: which mailbox started feeding underlag into the books, when, and
  who granted it, is the other half of the disconnect entry (BFNAR 2013:2 kap 8). Written by hand for the reason given in
  disconnect(): safe columns only, never a token."""
  # Lowercased here rather than by an expression index, so the ON CONFLICT target matches the index exactly.
  address = email_address.strip().lower()
  saved = await repository.upsert_grant(
    session,
    {
      "company_id": company_id,
      "provider": provider,
      "email_address": address,
      "connected_by": user_id,
      "encrypted_refresh_token": encrypt_token(refresh_token),
      "encrypted_access_token": encrypt_token(access_token),
      "access_token_expires_at": expires_at,
      "scopes": scopes,
    },
  )
  if saved.error is not None:
    raise RuntimeError(f"Failed to save mail connection: {saved.error['message']}")

  audit = await repository.insert_audit(
    session,
    user_id=user_id,
    company_id=company_id,
    action="INSERT",
    record_id=saved.rows[0]["id"],
    description=f"Brevlåda ansluten: {address} ({provider})",
    old_state=None,
    new_state={"email_address": address, "provider": provider, "scopes": scopes},
  )
  # The grant is saved either way: a missing note is surfaced loudly rather than undoing a connection the person just approved.
  if audit.error is not None:
    log.error("mailbox connected but the audit entry failed to write", {"companyId": str(company_id), "error": audit.error["message"]})


async def _mark_needs_reconsent(session: AsyncSession, connection_id: UUID, code: str, read_at: datetime | None = None) -> None:
  await repository.park(session, connection_id, code, datetime.now(UTC), read_at)


async def get_access_token(session: AsyncSession, connection: MailConnectionRow, origin: str) -> str | None:
  """A usable access token for one connection, refreshing when it has expired. None rather than an exception when the grant is
  dead: one revoked mailbox must shrink the hunt, never abort it."""
  expires_at = connection.access_token_expires_at
  # 60s of slack so a token cannot expire mid-request.
  if connection.encrypted_access_token and expires_at and expires_at - timedelta(seconds=60) > datetime.now(UTC):
    try:
      return decrypt_token(connection.encrypted_access_token)
    except Exception:
      # Fall through to a refresh: an undecryptable token means the key rotated, which a refresh repairs.
      log.info("a stored mailbox access token could not be read; refreshing", {"connectionId": str(connection.id)})

  try:
    client = google_oauth.google_mail_client(origin)
    refresh_token = decrypt_token(connection.encrypted_refresh_token)
    refreshed = await google_oauth.refresh_access_token(client, refresh_token)
    await repository.store_access_token(session, connection.id, encrypt_token(refreshed.access_token), refreshed.expires_at)
    await _reseal_refresh_token(session, connection, refresh_token)
    return refreshed.access_token
  except Exception as error:
    if isinstance(error, MailTokenRefreshError) and error.permanent:
      await _mark_needs_reconsent(session, connection.id, "invalid_grant")
    if isinstance(error, MailTokenKeyError):
      # A configuration error, not a dead grant: the row is left as it is so restoring the key brings it back, and it is loud
      # because every search of this mailbox fails until then.
      log.error(  # noqa: TRY400 (the TS log line)
        "a mailbox grant cannot be read: its encryption key is missing or malformed", {"connectionId": str(connection.id), "error": str(error)}
      )
    return None


async def _reseal_refresh_token(session: AsyncSession, connection: MailConnectionRow, refresh_token: str) -> None:
  """Re-seal a legacy refresh token with the dedicated key, once, when reading it anyway: the stored grants move to
  MAIL_TOKEN_ENCRYPTION_KEY as they are used, without a migration that would need both keys in one place. Only the ciphertext as
  it was read is replaced. Best effort: a failed write leaves a legacy token that still reads."""
  if not should_reseal(connection.encrypted_refresh_token):
    return
  try:
    written = await repository.replace_refresh_token(session, connection.id, connection.encrypted_refresh_token, encrypt_token(refresh_token))
    if written.error is not None:
      log.warn("could not re-seal a mailbox grant", {"connectionId": str(connection.id), "error": written.error["message"]})
  except Exception as error:
    log.warn("could not re-seal a mailbox grant", {"connectionId": str(connection.id), "error": error_name(error)})


async def touch_searched(session: AsyncSession, connection_id: UUID) -> None:
  await repository.touch_searched(session, connection_id, datetime.now(UTC))


async def revoke_stored_grant(session: AsyncSession, grant: StoredGrant) -> GrantRevocation:
  """Revoke a stored grant at the provider, before our copy of it goes.

  Deleting the row destroys only our copy: the grant itself stays live at Google until someone revokes it. Best effort by
  contract, it never raises, and the caller removes the row whatever this returns.

  A mailbox connected for two companies is one Google grant (one account, one OAuth client), so while another active connection
  reads the same address the grant is left alone: revoking it for one company would disconnect the other at Google, silently, on
  its next search."""
  if not grant.encrypted_refresh_token:
    return "no_token"
  if grant.provider != "gmail":
    log.warn("no revocation call exists for this provider", {"connectionId": str(grant.id), "provider": grant.provider})
    return "failed"

  others = await repository.count_other_readers(session, grant.id, grant.provider, grant.email_address)
  if others.error is not None:
    # Unknown is not "not shared": revoking on a guess could cut off another company's mailbox, and our copy is destroyed either
    # way.
    log.warn("could not tell whether a mailbox grant is shared, so it was not revoked", {"connectionId": str(grant.id), "error": others.error["message"]})
    return "failed"
  if others.rows[0]["count"] > 0:
    return "shared"

  try:
    token = decrypt_token(grant.encrypted_refresh_token)
  except Exception:
    log.warn("could not decrypt a mailbox grant to revoke it", {"connectionId": str(grant.id)})
    return "failed"
  result = await revoke_google_token(token)
  if result.outcome == "failed":
    log.warn("google did not confirm revoking a mailbox grant", {"connectionId": str(grant.id), "status": result.status, "error": result.error})
  return result.outcome


async def list_grants_connected_by(session: AsyncSession, user_id: UUID) -> list[StoredGrant]:
  """Every grant one person connected, in every company: exactly the rows the account erasure shreds. Read before it runs,
  because afterwards there is no token left to revoke with."""
  fetched = await repository.read_grants_connected_by(session, user_id)
  if fetched.error is not None:
    raise RuntimeError(f"Failed to read mailbox grants: {fetched.error['message']}")
  return [StoredGrant(**row) for row in fetched.rows]


async def list_connection_ids(session: AsyncSession, company_id: UUID) -> list[UUID]:
  """Every mailbox connection a company holds, in any state."""
  fetched = await repository.read_ids(session, company_id)
  if fetched.error is not None:
    raise RuntimeError(f"Failed to read mail connections: {fetched.error['message']}")
  return [row["id"] for row in fetched.rows]


async def find_connection_owner(session: AsyncSession, company_id: UUID, connection_id: UUID) -> ConnectionOwner | None:
  """Who connected a mailbox of this company, or None when the company has no such connection."""
  fetched = await repository.read_owner(session, company_id, connection_id)
  if fetched.error is not None:
    raise RuntimeError(f"Failed to read mail connection: {fetched.error['message']}")
  return ConnectionOwner(fetched.rows[0]["connected_by"]) if fetched.rows else None


async def disconnect(session: AsyncSession, company_id: UUID, connection_id: UUID, user_id: UUID) -> None:
  # Read the row before it goes: the audit entry names the mailbox that stopped being searched, and the token is what Google
  # needs to revoke.
  existing = (await repository.read_grant(session, company_id, connection_id)).rows
  grant = StoredGrant(**existing[0]) if existing else None

  # Revoked while the token still exists: once the row is deleted nothing here could ever end the grant at Google. A Google that
  # is slow or down never keeps a person from disconnecting, since the delete runs whatever the answer was.
  revocation = await revoke_stored_grant(session, grant) if grant else None

  # Hard delete: the point of disconnecting is that the token is gone. Receipts already approved stay, because they belong to
  # the bookkeeping now.
  deleted = await repository.delete(session, company_id, connection_id)
  # A failed delete must not leave an audit entry claiming the mailbox was disconnected when the row is still here. If Google
  # already revoked the grant, the next search parks the row as needs_reconsent (invalid_grant).
  if deleted.error is not None:
    if revocation == "revoked":
      log.warn("mailbox grant revoked at google but the row could not be deleted", {"connectionId": str(connection_id), "companyId": str(company_id)})
    raise RuntimeError(deleted.error["message"])
  if grant is None:
    return

  # BFNAR 2013:2 kap 8 (behandlingshistorik): which mailboxes feed underlag into the books is a control over how
  # räkenskapsinformation is produced, so switching one off has to be reconstructable years later.
  #
  # Written by hand rather than by the write_audit_log trigger the accounting tables use: that copies the whole row into
  # audit_log, which would keep an encrypted refresh token after the point of the delete was to destroy it. Only the safe columns
  # are recorded.
  audit = await repository.insert_audit(
    session,
    user_id=user_id,
    company_id=company_id,
    action="DELETE",
    record_id=connection_id,
    description=f"Brevlåda frånkopplad: {grant.email_address} ({grant.provider})",
    old_state={"email_address": grant.email_address, "provider": grant.provider},
    # Whether the provider confirmed the grant is gone, as an outcome only.
    new_state={"provider_revocation": revocation},
  )
  # Not rolled back: the credential is destroyed and the note about it is missing. Recreating the credential to keep them in step
  # would be worse than a missing note, so the gap is surfaced loudly instead of hidden.
  if audit.error is not None:
    log.error(
      "mailbox disconnected but the audit entry failed to write",
      {"connectionId": str(connection_id), "companyId": str(company_id), "error": audit.error["message"]},
    )
