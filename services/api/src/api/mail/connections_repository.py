"""Queries of the mailbox grants (mail_connections). Accounted read the table with the service role only: it has row security
and no policies, precisely so a live refresh token can never be selected by a browser session. No route answers with a row of
these queries; api.mail.connections projects what may leave."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_json import js_stringify, to_js_value
from api.documents.repository import Fetched, fetch

type Row = dict[str, Any]
type Id = UUID | str


async def read_summaries(session: AsyncSession, company_id: Id) -> Fetched:
  return await fetch(
    session,
    """SELECT id, provider, email_address, scope_label, status, scopes, last_searched_at, last_error_code
         FROM mail_connections WHERE company_id = CAST(:c AS uuid) ORDER BY created_at""",
    {"c": company_id},
  )


async def read_active(session: AsyncSession, company_id: Id) -> Fetched:
  return await fetch(
    session,
    """SELECT id, company_id, provider, email_address, encrypted_refresh_token, encrypted_access_token, access_token_expires_at,
              scope_label, status, scopes, updated_at
         FROM mail_connections WHERE company_id = CAST(:c AS uuid) AND status = 'active'""",
    {"c": company_id},
  )


async def read_active_one(session: AsyncSession, company_id: Id, connection_id: Id) -> Fetched:
  return await fetch(
    session,
    """SELECT id, company_id, provider, email_address, encrypted_refresh_token, encrypted_access_token, access_token_expires_at,
              scope_label, status
         FROM mail_connections
        WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid) AND status = 'active'""",
    {"id": str(connection_id), "c": str(company_id)},
  )


async def upsert_grant(session: AsyncSession, values: Row) -> Fetched:
  return await fetch(
    session,
    """INSERT INTO mail_connections (company_id, provider, email_address, connected_by, encrypted_refresh_token, encrypted_access_token,
                                     access_token_expires_at, scopes, status, last_error_code, last_error_at)
       VALUES (:company_id, :provider, :email_address, :connected_by, :encrypted_refresh_token, :encrypted_access_token,
               :access_token_expires_at, :scopes, 'active', NULL, NULL)
       ON CONFLICT (company_id, provider, email_address) DO UPDATE SET
         connected_by = EXCLUDED.connected_by, encrypted_refresh_token = EXCLUDED.encrypted_refresh_token,
         encrypted_access_token = EXCLUDED.encrypted_access_token, access_token_expires_at = EXCLUDED.access_token_expires_at,
         scopes = EXCLUDED.scopes, status = EXCLUDED.status, last_error_code = NULL, last_error_at = NULL
       RETURNING id""",
    values,
  )


async def insert_audit(
  session: AsyncSession, *, user_id: Id, company_id: Id, action: str, record_id: Id, description: str, old_state: Any, new_state: Any
) -> Fetched:
  return await fetch(
    session,
    """INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, description, old_state, new_state)
       VALUES (:u, :c, :a, 'mail_connections', :r, :d, CAST(:o AS jsonb), CAST(:n AS jsonb))""",
    {
      "u": user_id,
      "c": company_id,
      "a": action,
      "r": record_id,
      "d": description,
      "o": None if old_state is None else js_stringify(to_js_value(old_state)),
      "n": js_stringify(to_js_value(new_state)),
    },
  )


async def park(session: AsyncSession, connection_id: Id, code: str, at: datetime, read_at: datetime | None) -> Fetched:
  """needs_reconsent; with `read_at`, only if the row has not changed since it was read."""
  return await fetch(
    session,
    """UPDATE mail_connections SET status = 'needs_reconsent', last_error_code = :code, last_error_at = :at
        WHERE id = :id AND (CAST(:read_at AS timestamptz) IS NULL OR updated_at = :read_at)""",
    {"id": connection_id, "code": code, "at": at, "read_at": read_at},
  )


async def store_access_token(session: AsyncSession, connection_id: Id, encrypted: str, expires_at: datetime) -> Fetched:
  return await fetch(
    session,
    "UPDATE mail_connections SET encrypted_access_token = :t, access_token_expires_at = :e WHERE id = :id",
    {"id": connection_id, "t": encrypted, "e": expires_at},
  )


async def replace_refresh_token(session: AsyncSession, connection_id: Id, read: str, encrypted: str) -> Fetched:
  """Only over the ciphertext as it was read, so a reconnect in between wins."""
  return await fetch(
    session,
    "UPDATE mail_connections SET encrypted_refresh_token = :t WHERE id = :id AND encrypted_refresh_token = :read",
    {"id": connection_id, "t": encrypted, "read": read},
  )


async def touch_searched(session: AsyncSession, connection_id: Id, at: datetime) -> Fetched:
  return await fetch(session, "UPDATE mail_connections SET last_searched_at = :at WHERE id = :id", {"id": connection_id, "at": at})


async def count_other_readers(session: AsyncSession, connection_id: Id, provider: str, email_address: str) -> Fetched:
  """Other active connections, in any company, that read the same mailbox."""
  return await fetch(
    session,
    "SELECT count(*) AS count FROM mail_connections WHERE provider = :p AND email_address = :e AND status = 'active' AND id <> :id",
    {"id": connection_id, "p": provider, "e": email_address},
  )


async def read_grants_connected_by(session: AsyncSession, user_id: Id) -> Fetched:
  """In every company: exactly the rows the account erasure shreds."""
  return await fetch(
    session,
    "SELECT id, provider, email_address, encrypted_refresh_token FROM mail_connections WHERE connected_by = CAST(:u AS uuid) AND encrypted_refresh_token <> ''",
    {"u": user_id},
  )


async def read_ids(session: AsyncSession, company_id: Id) -> Fetched:
  return await fetch(session, "SELECT id FROM mail_connections WHERE company_id = CAST(:c AS uuid)", {"c": company_id})


async def read_owner(session: AsyncSession, company_id: Id, connection_id: Id) -> Fetched:
  return await fetch(
    session,
    "SELECT connected_by FROM mail_connections WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
    {"id": connection_id, "c": company_id},
  )


async def read_grant(session: AsyncSession, company_id: Id, connection_id: Id) -> Fetched:
  return await fetch(
    session,
    """SELECT id, email_address, provider, encrypted_refresh_token FROM mail_connections
        WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)""",
    {"id": connection_id, "c": company_id},
  )


async def delete(session: AsyncSession, company_id: Id, connection_id: Id) -> Fetched:
  return await fetch(
    session, "DELETE FROM mail_connections WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)", {"id": connection_id, "c": company_id}
  )
