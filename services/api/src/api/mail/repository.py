"""Queries of the email extension: company_sending_domains and the invoice delivery a provider report names.

Reads and writes answer supabase-js's `{data, error}` (`Fetched`). Accounted had two clients: the caller's, under RLS
(company_sending_domains_insert/update/delete: owners and admins only, here `user_is_company_admin`), and the service
role's, for the verification state the guard_company_sending_domain_tenant_write trigger refuses from a user (here
`as_service`, a savepoint without a session user).
"""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import database_error_fields
from api.common.js_json import js_stringify, to_js_value
from api.companies.permissions import user_is_company_admin
from api.corporate.repository import as_service
from api.documents.repository import Fetched, fetch

type Row = dict[str, Any]

# PostgREST's answers to a write its policies let touch no row.
_RLS_VIOLATION = {"code": "42501", "message": 'new row violates row-level security policy for table "company_sending_domains"'}
_NO_ROW = {"code": "PGRST116", "message": "Cannot coerce the result to a single JSON object"}

_VERIFICATION_COLUMNS = frozenset({"resend_domain_id", "dns_records", "status", "verified_at", "last_checked_at"})
_SETTINGS_COLUMNS = frozenset({"sender_local_part", "sender_name", "enabled"})


def _single(fetched: Fetched) -> Fetched:
  """`.single()`: no row is an error."""
  return Fetched(rows=[], error=dict(_NO_ROW)) if fetched.error is None and not fetched.rows else fetched


def _assignments(values: Row, allowed: frozenset[str]) -> tuple[str, Row]:
  if unknown := values.keys() - allowed:
    raise ValueError(f"company_sending_domains: not written here: {', '.join(sorted(unknown))}")
  sets = ", ".join(f"{column} = CAST(:{column} AS jsonb)" if column == "dns_records" else f"{column} = :{column}" for column in values)
  params = {k: None if v is None else js_stringify(to_js_value(v)) if k == "dns_records" else v for k, v in values.items()}
  return sets, params


async def read_sending_domain(session: AsyncSession, company_id: UUID) -> Fetched:
  return await fetch(session, "SELECT * FROM company_sending_domains WHERE company_id = :c", {"c": company_id})


async def insert_sending_domain(session: AsyncSession, company_id: UUID, user_id: UUID, domain: str) -> Fetched:
  if not await user_is_company_admin(session, company_id, user_id):
    return Fetched(rows=[], error=dict(_RLS_VIOLATION))
  return _single(
    await fetch(
      session, "INSERT INTO company_sending_domains (company_id, domain, status) VALUES (:c, :d, 'pending') RETURNING *", {"c": company_id, "d": domain}
    )
  )


async def delete_sending_domain(session: AsyncSession, company_id: UUID, user_id: UUID, row_id: UUID) -> Fetched:
  if not await user_is_company_admin(session, company_id, user_id):
    return Fetched(rows=[])
  return await fetch(session, "DELETE FROM company_sending_domains WHERE id = :id AND company_id = :c", {"id": row_id, "c": company_id})


async def update_sender_settings(session: AsyncSession, company_id: UUID, user_id: UUID, row_id: UUID, values: Row) -> Fetched:
  if not await user_is_company_admin(session, company_id, user_id):
    return Fetched(rows=[], error=dict(_NO_ROW))
  sets, params = _assignments(values, _SETTINGS_COLUMNS)
  return _single(
    await fetch(session, f"UPDATE company_sending_domains SET {sets} WHERE id = :id AND company_id = :c RETURNING *", {**params, "id": row_id, "c": company_id})
  )


async def _update_as_service(session: AsyncSession, where: str, values: Row, params: Row) -> Fetched:
  """A write of the verification state. Executed directly, not through `fetch`: a savepoint begun inside `as_service`
  puts the session's user back (api.common.db.context applies it to every transaction that begins)."""
  sets, bound = _assignments(values, _VERIFICATION_COLUMNS)
  try:
    async with as_service(session):
      result = await session.execute(text(f"UPDATE company_sending_domains SET {sets} WHERE {where} RETURNING *"), {**bound, **params})
      rows = [dict(row) for row in result.mappings()]
  except SQLAlchemyError as e:
    fields = database_error_fields(e)
    if fields is None:
      raise
    return Fetched(rows=[], error=fields)
  return _single(Fetched(rows=rows))


async def bind_resend_domain(session: AsyncSession, company_id: UUID, row_id: UUID, domain: str, values: Row) -> Fetched:
  """Bind a Resend domain only to the claimed row, still carrying the registered domain and not yet bound: a concurrent
  delete and re-insert under the same id (another domain) matches no row."""
  return await _update_as_service(
    session, "id = :id AND company_id = :c AND domain = :d AND resend_domain_id IS NULL", values, {"id": row_id, "c": company_id, "d": domain}
  )


async def store_verification(session: AsyncSession, company_id: UUID, row_id: UUID, values: Row) -> Fetched:
  return await _update_as_service(session, "id = :id AND company_id = :c", values, {"id": row_id, "c": company_id})


async def read_by_resend_domain(session: AsyncSession, resend_domain_id: str) -> Fetched:
  """The row a Resend domain belongs to, whichever company's (the webhook names no company)."""
  return await fetch(session, "SELECT id, company_id, domain, verified_at FROM company_sending_domains WHERE resend_domain_id = :r", {"r": resend_domain_id})


async def read_delivery_recipients(session: AsyncSession, provider_message_id: str) -> Fetched:
  return await fetch(
    session,
    "SELECT to_addresses, cc_addresses, bcc_addresses FROM invoice_deliveries WHERE provider = 'resend' AND provider_message_id = :m",
    {"m": provider_message_id},
  )
