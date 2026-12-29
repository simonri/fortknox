"""Signing queries. A signer is found by the hash of their link or by their own id, and the row names the company: these reads
are text SQL, so the company scope of a signed-in member's session never hides a request of another company."""

from datetime import datetime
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


async def signable_document_row(session: AsyncSession, company_id: str, document_id: str) -> dict[str, Any] | None:
  sql = """SELECT id, company_id, user_id, file_name, mime_type, file_size_bytes, storage_path, sha256_hash, is_current_version
    FROM document_attachments WHERE company_id = :c AND id = :id"""
  return await _one(session, sql, {"c": UUID(company_id), "id": UUID(document_id)})


async def annual_report_version(session: AsyncSession, company_id: str, version_id: str) -> dict[str, Any] | None:
  """An årsredovisning version with the fiscal year it covers."""
  sql = """SELECT v.fiscal_period_id, v.status, v.content_hash, p.period_start, p.period_end
    FROM annual_report_versions v LEFT JOIN fiscal_periods p ON p.id = v.fiscal_period_id AND p.company_id = v.company_id
    WHERE v.company_id = :c AND v.id = :id"""
  return await _one(session, sql, {"c": UUID(company_id), "id": UUID(version_id)})


async def locked_personnummer(session: AsyncSession, signer_id: str) -> bytes | None:
  """The encrypted personnummer a signer is locked to."""
  sql = "SELECT lock_personnummer_encrypted FROM signing_signer_private WHERE signer_id = :id"
  stored: bytes | None = (await session.execute(text(sql), {"id": UUID(signer_id)})).scalar_one_or_none()
  return stored


async def _updated(session: AsyncSession, sql: str, params: dict[str, Any]) -> bool:
  return (await session.execute(text(f"{sql} RETURNING id"), params)).one_or_none() is not None


async def store_bankid_session(session: AsyncSession, signer_id: str, bankid_session_id: str, started_at: datetime) -> bool:
  """The signer's new BankID session; False when they are no longer pending."""
  sql = """UPDATE signing_request_signers
    SET bankid_session_id = :s, bankid_session_started_at = :at, poll_lease_until = NULL, last_error_code = NULL
    WHERE id = :id AND status = 'pending'"""
  return await _updated(session, sql, {"id": UUID(signer_id), "s": bankid_session_id, "at": started_at})


async def take_poll_lease(session: AsyncSession, signer_id: str, bankid_session_id: str, *, now: datetime, until: datetime) -> bool:
  """False when another poll holds the lease, or the session is no longer the signer's."""
  sql = """UPDATE signing_request_signers SET poll_lease_until = :until
    WHERE id = :id AND status = 'pending' AND bankid_session_id = :s AND (poll_lease_until IS NULL OR poll_lease_until < :now)"""
  return await _updated(session, sql, {"id": UUID(signer_id), "s": bankid_session_id, "now": now, "until": until})


async def release_poll_lease(session: AsyncSession, signer_id: str, bankid_session_id: str) -> None:
  sql = "UPDATE signing_request_signers SET poll_lease_until = NULL WHERE id = :id AND bankid_session_id = :s"
  await session.execute(text(sql), {"id": UUID(signer_id), "s": bankid_session_id})


async def end_bankid_session(session: AsyncSession, signer_id: str, bankid_session_id: str, last_error_code: str | None) -> None:
  sql = """UPDATE signing_request_signers SET bankid_session_id = NULL, poll_lease_until = NULL, last_error_code = :code
    WHERE id = :id AND status = 'pending' AND bankid_session_id = :s"""
  await session.execute(text(sql), {"id": UUID(signer_id), "s": bankid_session_id, "code": last_error_code})


async def decline_request(session: AsyncSession, request_id: str, at: datetime) -> bool:
  """False when the request is no longer open."""
  sql = "UPDATE signing_requests SET status = 'declined', declined_at = :at WHERE id = :id AND status = 'open'"
  return await _updated(session, sql, {"id": UUID(request_id), "at": at})


async def decline_signer(session: AsyncSession, signer_id: str, at: datetime, reason: str | None) -> None:
  sql = """UPDATE signing_request_signers
    SET status = 'declined', declined_at = :at, decline_reason = :reason, bankid_session_id = NULL, poll_lease_until = NULL
    WHERE id = :id AND status = 'pending'"""
  await session.execute(text(sql), {"id": UUID(signer_id), "at": at, "reason": reason})


async def _all(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  return [pg_row(row) for row in (await session.execute(text(sql), params)).mappings()]


# ── The sender's requests ──


async def member_ids(session: AsyncSession, company_id: UUID, user_ids: list[str]) -> set[str]:
  """Those of `user_ids` who are members of the company."""
  sql = "SELECT user_id FROM company_members WHERE company_id = :c AND user_id = ANY(:ids)"
  return {str(user_id) for user_id in await session.scalars(text(sql), {"c": company_id, "ids": [UUID(user_id) for user_id in user_ids]})}


async def insert_request(session: AsyncSession, values: dict[str, Any]) -> str:
  sql = """INSERT INTO signing_requests
      (company_id, created_by, created_via, document_id, document_sha256, title, message, annual_report_version_id, expires_at)
    VALUES
      (:company_id, :created_by, :created_via, :document_id, :document_sha256, :title, :message, :annual_report_version_id, :expires_at)
    RETURNING id"""
  return str((await session.execute(text(sql), values)).scalar_one())


async def insert_signer(session: AsyncSession, values: dict[str, Any]) -> str:
  sql = """INSERT INTO signing_request_signers
      (company_id, signing_request_id, position, name, email, role_label, user_id, lock_kind, annual_report_signature_id, token_hash)
    VALUES
      (:company_id, :signing_request_id, :position, :name, :email, :role_label, :user_id, :lock_kind, :annual_report_signature_id, :token_hash)
    RETURNING id"""
  return str((await session.execute(text(sql), values)).scalar_one())


async def insert_personnummer_lock(session: AsyncSession, company_id: UUID, signer_id: str, digest: str, encrypted: bytes) -> None:
  sql = """INSERT INTO signing_signer_private (signer_id, company_id, lock_personnummer_hash, lock_personnummer_encrypted)
    VALUES (:s, :c, :digest, :encrypted)"""
  await session.execute(text(sql), {"s": UUID(signer_id), "c": company_id, "digest": digest, "encrypted": encrypted})


async def mark_link_sent(session: AsyncSession, signer_id: str, at: datetime) -> None:
  await session.execute(text("UPDATE signing_request_signers SET link_sent_at = :at WHERE id = :id"), {"id": UUID(signer_id), "at": at})


async def company_requests(
  session: AsyncSession, company_id: UUID, *, document_id: str | None, annual_report_version_id: str | None, status: str | None, limit: int
) -> list[dict[str, Any]]:
  """Newest first. `document_id`: as what was sent for signing, its signed copy or its evidence package."""
  params: dict[str, Any] = {"c": company_id, "limit": limit}
  where = ["company_id = :c"]
  if document_id:
    where.append(":document IN (document_id, signed_document_id, evidence_document_id)")
    params["document"] = UUID(document_id)
  if annual_report_version_id:
    where.append("annual_report_version_id = :version")
    params["version"] = UUID(annual_report_version_id)
  if status:
    where.append("status = :status")
    params["status"] = status
  sql = f"SELECT {_REQUEST_COLUMNS} FROM signing_requests WHERE {' AND '.join(where)} ORDER BY created_at DESC LIMIT :limit"
  return await _all(session, sql, params)


async def company_request(session: AsyncSession, company_id: UUID, request_id: str) -> dict[str, Any] | None:
  sql = f"SELECT {_REQUEST_COLUMNS} FROM signing_requests WHERE company_id = :c AND id = :id"
  return await _one(session, sql, {"c": company_id, "id": UUID(request_id)})


async def request_signers(session: AsyncSession, company_id: UUID, request_ids: list[str]) -> list[dict[str, Any]]:
  sql = f"SELECT {_SIGNER_COLUMNS} FROM signing_request_signers WHERE company_id = :c AND signing_request_id = ANY(:ids) ORDER BY position"
  return await _all(session, sql, {"c": company_id, "ids": [UUID(request_id) for request_id in request_ids]})


async def cancel_request(session: AsyncSession, company_id: UUID, request_id: str, at: datetime) -> bool:
  """False when the request is no longer open."""
  sql = "UPDATE signing_requests SET status = 'cancelled', cancelled_at = :at WHERE id = :id AND company_id = :c AND status = 'open'"
  return await _updated(session, sql, {"id": UUID(request_id), "c": company_id, "at": at})


async def running_sessions(session: AsyncSession, request_id: str) -> list[dict[str, Any]]:
  """The request's pending signers with a BankID signing in progress."""
  sql = """SELECT id, bankid_session_id FROM signing_request_signers
    WHERE signing_request_id = :r AND status = 'pending' AND bankid_session_id IS NOT NULL"""
  return await _all(session, sql, {"r": UUID(request_id)})


async def rotate_link(session: AsyncSession, signer_id: str, token_hash: str, at: datetime) -> bool:
  """The signer's new link, their session dropped; False when they are no longer pending."""
  sql = """UPDATE signing_request_signers
    SET token_hash = :hash, last_reminded_at = :at, bankid_session_id = NULL, poll_lease_until = NULL
    WHERE id = :id AND status = 'pending'"""
  return await _updated(session, sql, {"id": UUID(signer_id), "hash": token_hash, "at": at})


# ── The seal ──


async def signed_signers(session: AsyncSession, request_id: str) -> list[dict[str, Any]]:
  sql = """SELECT id, position, name, email, role_label, signed_at, bankid_given_name, bankid_surname
    FROM signing_request_signers WHERE signing_request_id = :r AND status = 'signed' ORDER BY position"""
  return await _all(session, sql, {"r": UUID(request_id)})


async def signature_evidence(session: AsyncSession, request_id: str) -> dict[str, dict[str, Any]]:
  """Each signed signer's masked personnummer, BankID signature and OCSP response (both base64), by signer id."""
  sql = """SELECT p.signer_id, p.personnummer_masked, p.signature_xml, p.ocsp_response
    FROM signing_signer_private p JOIN signing_request_signers s ON s.id = p.signer_id
    WHERE s.signing_request_id = :r AND s.status = 'signed'"""
  return {row["signer_id"]: row for row in await _all(session, sql, {"r": UUID(request_id)})}


async def company_org_number(session: AsyncSession, company_id: str) -> str | None:
  number: str | None = await session.scalar(text("SELECT org_number FROM companies WHERE id = :id"), {"id": UUID(company_id)})
  return number


async def user_email(session: AsyncSession, user_id: str) -> str | None:
  email: str | None = await session.scalar(text("SELECT email FROM users WHERE id = :id"), {"id": UUID(user_id)})
  return email


async def store_sealed_copies(session: AsyncSession, request_id: str, signed_document_id: str, evidence_document_id: str) -> bool:
  """False when another seal stored its copies first."""
  sql = """UPDATE signing_requests SET signed_document_id = :signed, evidence_document_id = :evidence
    WHERE id = :id AND status = 'completed' AND signed_document_id IS NULL AND evidence_document_id IS NULL"""
  return await _updated(session, sql, {"id": UUID(request_id), "signed": UUID(signed_document_id), "evidence": UUID(evidence_document_id)})


# ── The public check ──


async def completed_by_signed_copy(session: AsyncSession, sha256: str) -> dict[str, Any] | None:
  """The latest completed request whose signed copy, a document the system archived, has this hash."""
  sql = """SELECT r.id, r.company_id, r.title, r.completed_at
    FROM signing_requests r JOIN document_attachments d ON d.id = r.signed_document_id
    WHERE d.sha256_hash = :h AND d.upload_source = 'system' AND r.status = 'completed'
    ORDER BY r.completed_at DESC LIMIT 1"""
  return await _one(session, sql, {"h": sha256})


async def completed_by_original(session: AsyncSession, sha256: str) -> dict[str, Any] | None:
  sql = """SELECT id, company_id, title, completed_at FROM signing_requests
    WHERE document_sha256 = :h AND status = 'completed' ORDER BY completed_at DESC LIMIT 1"""
  return await _one(session, sql, {"h": sha256})
