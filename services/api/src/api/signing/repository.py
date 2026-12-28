"""Signing queries. A signer is found by the hash of their link or by their own id, and the row names the company: these reads
are text SQL, so the company scope of a signed-in member's session never hides a request of another company."""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row

_REQUEST_COLUMNS = """id, company_id, created_by, created_via, document_id, document_sha256, title, message, annual_report_version_id,
  status, expires_at, completed_at, declined_at, cancelled_at, signed_document_id, evidence_document_id, created_at"""
_SIGNER_COLUMNS = """id, company_id, signing_request_id, position, name, email, role_label, user_id, lock_kind, annual_report_signature_id,
  link_sent_at, last_reminded_at, status, bankid_session_id, bankid_session_started_at, signed_at, bankid_given_name, bankid_surname,
  declined_at, decline_reason, last_error_code, created_at"""


async def _one(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
  row = (await session.execute(text(sql), params)).mappings().one_or_none()
  return pg_row(row) if row is not None else None


async def signer_by_token_hash(session: AsyncSession, token_hash: str) -> dict[str, Any] | None:
  return await _one(session, f"SELECT {_SIGNER_COLUMNS} FROM signing_request_signers WHERE token_hash = :h", {"h": token_hash})


async def signer_by_id(session: AsyncSession, signer_id: str) -> dict[str, Any] | None:
  return await _one(session, f"SELECT {_SIGNER_COLUMNS} FROM signing_request_signers WHERE id = :id", {"id": UUID(signer_id)})


async def request_by_id(session: AsyncSession, request_id: str) -> dict[str, Any] | None:
  return await _one(session, f"SELECT {_REQUEST_COLUMNS} FROM signing_requests WHERE id = :id", {"id": UUID(request_id)})


async def company_is_live(session: AsyncSession, company_id: str) -> bool:
  sql = "SELECT EXISTS (SELECT 1 FROM companies WHERE id = :id AND archived_at IS NULL)"
  return bool((await session.execute(text(sql), {"id": UUID(company_id)})).scalar_one())


async def company_name_and_team(session: AsyncSession, company_id: str) -> dict[str, Any] | None:
  return await _one(session, "SELECT name, team_id FROM companies WHERE id = :id", {"id": UUID(company_id)})


async def profile_name(session: AsyncSession, user_id: str) -> str | None:
  name: str | None = (await session.execute(text("SELECT full_name FROM profiles WHERE id = :id"), {"id": UUID(user_id)})).scalar_one_or_none()
  return name


async def company_logo_url(session: AsyncSession, company_id: str) -> str | None:
  sql = "SELECT logo_url FROM company_settings WHERE company_id = :c"
  url: str | None = (await session.execute(text(sql), {"c": UUID(company_id)})).scalar_one_or_none()
  return url


async def document_file(session: AsyncSession, company_id: str, document_id: str) -> dict[str, Any] | None:
  sql = "SELECT file_name, storage_path FROM document_attachments WHERE company_id = :c AND id = :id"
  return await _one(session, sql, {"c": UUID(company_id), "id": UUID(document_id)})


async def signers_as_shown(session: AsyncSession, request_id: str) -> list[dict[str, Any]]:
  """Everyone asked to sign, without their addresses."""
  sql = "SELECT position, name, role_label, status, signed_at FROM signing_request_signers WHERE signing_request_id = :r ORDER BY position"
  return [pg_row(row) for row in (await session.execute(text(sql), {"r": UUID(request_id)})).mappings()]
