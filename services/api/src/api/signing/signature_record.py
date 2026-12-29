"""Recording a BankID signature: the SQL function record_signing_signature (migrations 20261025200000, 20261025200200) as a service, and
the only place that signs a signer. The checks under lock (the request open, the årsredovisning version still waiting for signatures, the
signer pending, this BankID session theirs, the person the one the signer is locked to), the session consumed, the evidence, the signer's
row, the årsredovisning slot it fills, and the request completed by its last signature: whole or not at all."""

import json
import re
from collections.abc import Mapping
from typing import Any, Final, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.journal_rpc import RpcError, as_rpc_error
from api.bookkeeping.rows import pg_row
from api.common.db import sanctioned

_SHA256: Final = re.compile(r"[0-9a-f]{64}")


class SignatureEvidence(TypedDict):
  given_name: str
  surname: str
  personnummer_hash: str
  # What the Signeringsbevis prints for the signer.
  personnummer_masked: str
  completed_at: str
  user_visible_data: str
  signature_xml: str
  ocsp_response: str


class RecordedSignature(TypedDict):
  signed_at: str
  # The signature was the request's last one.
  completed: bool


async def _row(session: AsyncSession, sql: str, **params: Any) -> Mapping[str, Any] | None:
  row = (await session.execute(text(sql), params)).mappings().one_or_none()
  return dict(row) if row is not None else None


def _complete(evidence: SignatureEvidence) -> bool:
  names = (evidence["given_name"], evidence["surname"])
  rest = (evidence["user_visible_data"], evidence["signature_xml"], evidence["ocsp_response"], evidence["completed_at"])
  return _SHA256.fullmatch(evidence["personnummer_hash"]) is not None and all(name.strip(" ") for name in names) and all(rest)


@as_rpc_error
async def record_signing_signature(session: AsyncSession, signer_id: UUID, session_id: str, evidence: SignatureEvidence) -> RecordedSignature | str:
  """The recorded signature, or the code of the refusal. A database error or a slot that no longer waits raises RpcError."""
  if not _complete(evidence):
    return "SIGNING_EVIDENCE_INCOMPLETE"
  request_id = await session.scalar(text("SELECT signing_request_id FROM signing_request_signers WHERE id = :s"), {"s": signer_id})
  if request_id is None:
    return "SIGNING_SIGNER_NOT_FOUND"

  # Lock order: request, then version, then signer (every writer of a request's signers takes the request first).
  request = await _row(
    session,
    "SELECT status, expires_at <= clock_timestamp() AS expired, annual_report_version_id, document_sha256 FROM signing_requests WHERE id = :r FOR UPDATE",
    r=request_id,
  )
  if request is None or request["status"] != "open" or request["expired"]:
    return "SIGNING_REQUEST_CLOSED"
  version_id = request["annual_report_version_id"]
  if version_id is not None:
    version = await _row(session, "SELECT status FROM annual_report_versions WHERE id = :v FOR SHARE", v=version_id)
    if version is None or version["status"] != "ready_for_signature":
      return "SIGNING_SUBJECT_CHANGED"

  signer = await _row(session, "SELECT * FROM signing_request_signers WHERE id = :s FOR UPDATE", s=signer_id)
  if signer is None or signer["status"] != "pending":
    return "SIGNING_SIGNER_NOT_PENDING"
  if signer["bankid_session_id"] != session_id:
    return "SIGNING_SESSION_MISMATCH"
  if not await _is_the_locked_person(session, signer, evidence["personnummer_hash"]):
    return "SIGNING_SIGNER_MISMATCH"

  # A BankID session signs once.
  consume = "INSERT INTO bankid_consumed_sessions (session_id) VALUES (:id) ON CONFLICT (session_id) DO NOTHING RETURNING session_id"
  if await _row(session, consume, id=session_id) is None:
    return "SIGNING_SESSION_CONSUMED"

  async with sanctioned(session, recording_signature=signer_id):
    signed_at = await _sign(session, signer, session_id, evidence)
    if signer["annual_report_signature_id"] is not None:
      await _fill_slot(session, request_id, request, signer, evidence, signed_at)

  waiting = "SELECT EXISTS (SELECT 1 FROM signing_request_signers WHERE signing_request_id = :r AND status <> 'signed') AS any"
  completed = not await session.scalar(text(waiting), {"r": request_id})
  if completed:
    await session.execute(text("UPDATE signing_requests SET status = 'completed', completed_at = clock_timestamp() WHERE id = :r"), {"r": request_id})
  return {"signed_at": pg_row({"signed_at": signed_at})["signed_at"], "completed": completed}


async def _is_the_locked_person(session: AsyncSession, signer: Mapping[str, Any], personnummer_hash: str) -> bool:
  private = await _row(session, "SELECT lock_personnummer_hash FROM signing_signer_private WHERE signer_id = :s FOR UPDATE", s=signer["id"])
  if signer["lock_kind"] == "personnummer":
    return private is not None and private["lock_personnummer_hash"] == personnummer_hash
  if signer["lock_kind"] == "member":
    login = "SELECT 1 AS found FROM bankid_identities WHERE user_id = :u AND personal_number_hash = :h"
    return await _row(session, login, u=signer["user_id"], h=personnummer_hash) is not None
  return True


async def _sign(session: AsyncSession, signer: Mapping[str, Any], session_id: str, evidence: SignatureEvidence) -> Any:
  await session.execute(
    text("""INSERT INTO signing_signer_private AS p
        (signer_id, company_id, bankid_personnummer_hash, personnummer_masked, signature_xml, ocsp_response, bankid_session_id)
      VALUES (:s, :c, :hash, nullif(:masked, ''), :xml, :ocsp, :session)
      ON CONFLICT (signer_id) DO UPDATE SET
        bankid_personnummer_hash = EXCLUDED.bankid_personnummer_hash, personnummer_masked = EXCLUDED.personnummer_masked,
        signature_xml = EXCLUDED.signature_xml, ocsp_response = EXCLUDED.ocsp_response,
        bankid_session_id = EXCLUDED.bankid_session_id, lock_personnummer_encrypted = NULL"""),
    {
      "s": signer["id"],
      "c": signer["company_id"],
      "hash": evidence["personnummer_hash"],
      "masked": evidence["personnummer_masked"],
      "xml": evidence["signature_xml"],
      "ocsp": evidence["ocsp_response"],
      "session": session_id,
    },
  )
  # TIC's clock may run a moment ahead of the database's.
  return await session.scalar(
    text("""UPDATE signing_request_signers
      SET status = 'signed', signed_at = least(CAST(CAST(:completed AS text) AS timestamptz), clock_timestamp()),
          bankid_given_name = :given, bankid_surname = :surname, user_visible_data = :visible, poll_lease_until = NULL, last_error_code = NULL
      WHERE id = :s RETURNING signed_at"""),
    {
      "s": signer["id"],
      "completed": evidence["completed_at"],
      "given": evidence["given_name"].strip(" "),
      "surname": evidence["surname"].strip(" "),
      "visible": evidence["user_visible_data"],
    },
  )


async def _fill_slot(
  session: AsyncSession, request_id: UUID, request: Mapping[str, Any], signer: Mapping[str, Any], evidence: SignatureEvidence, signed_at: Any
) -> None:
  data = {
    "signing_request_id": str(request_id),
    "signing_signer_id": str(signer["id"]),
    "given_name": evidence["given_name"].strip(" "),
    "surname": evidence["surname"].strip(" "),
    "document_sha256": request["document_sha256"],
  }
  filled = await _row(
    session,
    """UPDATE arsredovisning_signature_requests
      SET status = 'signed', signed_at = :at, signing_method = 'bankid', evidence_reference = :reference, evidence_recorded_by = :by,
          evidence_recorded_at = clock_timestamp(),
          bankid_signature_data = CAST(:data AS jsonb) || jsonb_build_object('completed_at', CAST(CAST(:completed AS text) AS timestamptz))
      WHERE id = :slot AND company_id = :c AND annual_report_version_id = :v AND status = 'pending' RETURNING id""",
    at=signed_at,
    reference=f"receipt:signing/{request_id}/{signer['id']}",
    by=signer["user_id"],
    data=json.dumps(data),
    completed=evidence["completed_at"],
    slot=signer["annual_report_signature_id"],
    c=signer["company_id"],
    v=request["annual_report_version_id"],
  )
  if filled is None:
    raise RpcError("SIGNING_SLOT_NOT_PENDING: the årsredovisning slot is no longer waiting for this signature", "23514")
