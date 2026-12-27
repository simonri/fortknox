"""The signer slots of an årsredovisning (src/lib/bokslut/arsredovisning/signature-service.ts)."""

from datetime import UTC, datetime
from typing import Any, Literal, NamedTuple, NotRequired, TypedDict, cast
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.annual_report import repository
from api.annual_report.workflow_schemas import AuditorOpinion
from api.bookkeeping.rows import pg_error_message
from api.closing.rows import column_values

type SigningMethod = Literal["paper_original", "advanced_e_signature", "bankid", "bolagsverket"]


class SignatureRequest(TypedDict):
  id: str
  user_id: str | None
  company_id: str
  fiscal_period_id: str
  role: str
  signer_name: str
  status: Literal["pending", "signed", "declined"]
  signed_at: str | None
  created_at: str
  updated_at: str
  annual_report_version_id: str | None
  signing_method: SigningMethod | None
  evidence_reference: str | None
  evidence_recorded_at: str | None


class StoredSignatureRequest(SignatureRequest):
  """The whole row, as a write answers with it."""

  signer_personnummer_encrypted: NotRequired[None]
  signer_personnummer_hash: str | None
  bankid_signature_data: Any
  evidence_recorded_by: str | None
  pateckning_opinion: AuditorOpinion | None
  pateckning_firm_name: str | None


class Pateckning(NamedTuple):
  """The revisor's påteckning: the revisionsberättelse's opinion and the revisionsbolag, frozen on the slot as it is signed. Board
  slots carry none."""

  opinion: AuditorOpinion
  firm_name: str | None


async def list_signature_requests(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> list[SignatureRequest]:
  """The roster being prepared (the pending slots bound to no version) when there is one, else the slots of the version whose slots
  were created last."""
  rows = await repository.signature_requests(session, company_id, fiscal_period_id)
  roster = [row for row in rows if row.annual_report_version_id is None and row.status == "pending"]
  bound = [row for row in rows if row.annual_report_version_id is not None]
  if not roster and bound:
    latest = max(bound, key=lambda row: row.created_at)
    roster = [row for row in bound if row.annual_report_version_id == latest.annual_report_version_id]
  return [cast(SignatureRequest, column_values(row, tuple(SignatureRequest.__annotations__))) for row in roster or rows]


async def create_signature_request(
  session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: UUID, *, role: str, signer_name: str
) -> StoredSignatureRequest:
  """Record who is to sign: one slot per styrelseledamot, VD or revisor."""
  try:
    row = await repository.insert_signature_request(
      session, user_id=user_id, company_id=company_id, fiscal_period_id=fiscal_period_id, role=role, signer_name=signer_name, status="pending"
    )
  except DBAPIError as error:
    raise RuntimeError(f"Failed to create signature request: {pg_error_message(error)}") from error
  return cast(StoredSignatureRequest, column_values(row))


async def mark_signature_signed(
  session: AsyncSession,
  company_id: UUID,
  request_id: UUID,
  *,
  fiscal_period_id: UUID,
  annual_report_version_id: UUID,
  signing_method: SigningMethod | None,
  evidence_reference: str,
  evidence_recorded_by: UUID,
  signed_at: datetime | None = None,
  bankid_signature_data: dict[str, Any] | None = None,
  pateckning: Pateckning | None = None,
) -> StoredSignatureRequest:
  """Mark a slot as signed. A trigger blocks further changes to a signed slot, so this is a one-way transition."""
  now = datetime.now(UTC)
  evidence: dict[str, Any] = {
    "signed_at": signed_at or now,
    "signing_method": signing_method,
    "evidence_reference": evidence_reference,
    "evidence_recorded_by": evidence_recorded_by,
    "evidence_recorded_at": now,
  }
  if bankid_signature_data is not None:
    evidence["bankid_signature_data"] = bankid_signature_data
  if pateckning:
    evidence |= {"pateckning_opinion": pateckning.opinion, "pateckning_firm_name": pateckning.firm_name}
  try:
    row = await repository.sign_pending_request(session, company_id, fiscal_period_id, request_id, annual_report_version_id, **evidence)
  except DBAPIError as error:
    raise RuntimeError(f"Failed to mark signature signed: {pg_error_message(error)}") from error
  if row is None:
    raise RuntimeError("Failed to mark signature signed: the slot is not pending or belongs to another version")
  return cast(StoredSignatureRequest, column_values(row))
