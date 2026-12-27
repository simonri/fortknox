"""Corporate (Bolaget) services. Stubs for the parts other modules need before corporate is ported (PLAN 4.10)."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.commitments_switch import commitments_enabled_for
from api.common.port_stub import PortStub
from api.corporate import repository
from api.corporate.share_capital_reconciliation import ShareCapitalReconciliation


async def company_identity(ctx: Any) -> Any:
  """src/lib/bolaget/capital/ku31.ts companyIdentity: the company name and org_number for KU31.
  Stub (tests only: platform.delta.07's org-number-doors test)."""
  raise PortStub("src/lib/bolaget/capital/ku31.ts:companyIdentity")


async def company_for_pdf(session: Any, company_id: Any) -> Any:
  """src/lib/bolaget/session.ts companyForPdf: the company as a Bolaget document prints it. Stub (tests only: platform.delta.07's org-number-doors test)."""
  raise PortStub("src/lib/bolaget/session.ts:companyForPdf")


async def create_share_class(ctx: Any, input_: Any) -> Any:
  """src/lib/bolaget/share-register.ts createShareClass (updateShareClass writes the same rows). The port carries the
  share_classes INSERT/UPDATE/DELETE policies' user_is_company_admin, which no trigger holds (aa_enforce_company_
  writer_role lets any writing member through). Stub tracked by the platform module gate's db_objects rows."""
  raise PortStub("src/lib/bolaget/share-register.ts:createShareClass")


async def load_roles(ctx: Any, as_of: str | None = None) -> Any:
  """src/lib/bolaget/roles.ts loadRoles (ctx = OperationContext): the company's roles over time, `{roles: [{role, active,
  party: {kind, name} | None, ...}], ...}`, `active` as of `as_of` (None: today). Stub (PLAN 4.10), needed by
  bookkeeping.api.13 (the årsredovisning's "Hämta från styrelsen")."""
  raise PortStub("src/lib/bolaget/roles.ts:loadRoles")


async def load_register_note_texts(session: Any, company_id: Any, balance_date: str) -> Any:
  """src/lib/commitments/disclosures.ts loadRegisterNoteTexts: what the registers in Avtal och åtaganden say in the
  årsredovisning on a balance date (annual_report.register_disclosures.RegisterDisclosureTexts), None outside the Bolaget
  rollout or when nothing is registered. Stub (PLAN 4.10) behind the rollout switch, needed by closing.api.02."""
  if not commitments_enabled_for(str(company_id)):
    return None
  raise PortStub("src/lib/commitments/disclosures.ts:loadRegisterNoteTexts")


async def load_share_capital_reconciliation(session: AsyncSession, company_id: UUID) -> ShareCapitalReconciliation | None:
  """src/lib/bolaget/share-register.ts loadShareCapitalReconciliation: the aktiebok as it stands today against the company settings.
  None without an entry in the aktiebok: there is then nothing to reconcile, never a mismatch. Stub (PLAN 4.10) for a company that
  keeps its aktiebok here, needed by closing.api.03."""
  if not await repository.has_share_register_events(session, company_id):
    return None
  raise PortStub("src/lib/bolaget/share-register.ts:loadShareCapitalReconciliation")
