"""Which object owns a verifikat, and what to do there instead (src/lib/core/bookkeeping/voucher-owner.ts,
bookkeeping.api.17).

Partial port by bookkeeping.delta.03: the routes that answer `owned_by` call voucher_owner_or_null, ported here with
its contract. resolve_voucher_owner is a stub (PLAN 4.10) until bookkeeping.api.17 ports the resolver: it walks to the
chain root with correctionChainRoot, which bookkeeping.delta.26 brings to correction_chain. Until then
voucher_owner_or_null answers None (its own answer for an owner it cannot read), so the routes answer `owned_by: null`.
"""

from typing import Any, Literal, NotRequired, TypedDict
from uuid import UUID

import structlog

from api.common.port_stub import PortStub

log = structlog.get_logger("voucher-owner")

type VoucherOwnerKind = Literal["invoice", "credit_note", "supplier_invoice", "supplier_credit_note", "accrual_schedule", "asset", "salary_run"]

type VoucherOwnerAction = Literal[
  "credit_invoice", "open_invoice", "credit_supplier_invoice", "open_supplier_invoice", "open_accrual", "open_asset", "open_salary_run"
]


class VoucherOwner(TypedDict):
  kind: VoucherOwnerKind
  owner_id: str
  label: str | None
  href: str
  action: VoucherOwnerAction
  action_href: str
  tool: str | None
  hint_sv: str
  hint_en: str


class VoucherOwnerEntry(TypedDict):
  """A verifikat as the resolver reads it; the source columns are fetched when absent."""

  id: str
  source_type: NotRequired[str | None]
  source_id: NotRequired[str | None]
  correction_of_id: NotRequired[str | None]
  reverses_id: NotRequired[str | None]


async def resolve_voucher_owner(session: Any, company_id: UUID | str, entry: VoucherOwnerEntry) -> VoucherOwner | None:
  """resolveVoucherOwner: the object that owns a verifikat, or None when it has none or the owner cannot be read."""
  raise PortStub("src/lib/core/bookkeeping/voucher-owner.ts:resolveVoucherOwner")


async def voucher_owner_or_null(session: Any, company_id: UUID | str, entry: VoucherOwnerEntry) -> VoucherOwner | None:
  """resolve_voucher_owner for a response that must not fail because of it: the owner is advice, so a read error
  answers None instead of failing the action it rides on."""
  try:
    return await resolve_voucher_owner(session, company_id, entry)
  except Exception as error:
    log.warning("voucher owner lookup failed; answering without an owner", companyId=str(company_id), entryId=entry["id"], error=str(error))
    return None
