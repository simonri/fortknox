"""The board's BankID signing of a locked årsredovisning (src/lib/bokslut/arsredovisning/bankid-signing.ts): what the workflow asks
of it. Sending a version to its board comes with closing.api.09."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.annual_report import repository


async def slot_covered_by_bankid_signing(session: AsyncSession, company_id: UUID, signature_id: UUID) -> bool:
  """Whether a slot is covered by a BankID request that is open or that someone has signed."""
  statuses = await repository.bankid_signer_statuses(session, company_id, signature_id)
  return any(signer == "signed" or request == "open" for signer, request in statuses)


async def cancel_signing_for_superseded_versions(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> None:
  """Open requests on versions a re-lock superseded can no longer be signed: they are cancelled."""
  await repository.cancel_signing_of_superseded_versions(session, company_id, fiscal_period_id)
