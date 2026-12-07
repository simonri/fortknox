"""The company's org number (port of src/lib/company/org-number.ts; effectiveOrgNumber ported early by
tenancy.delta.06 for the byrå overview, resolveOrgNumberChange by tenancy.delta.07 for the settings save, the rest is
tenancy.api.06's)."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.invariants.org_number import normalize_org_number, org_number_key
from api.companies.org_number_rule import OrgNumberChange, decide_org_number_change


def effective_org_number(settings_value: str | None, company_value: str | None) -> str | None:
  """The org number to show: the settings copy when it is one, else the companies copy when that is one, else
  whichever is non-empty (settings first). An empty or whitespace copy hides nothing."""
  settings = (settings_value or "").strip() or None
  company = (company_value or "").strip() or None
  if org_number_key(settings) is not None:
    return settings
  if org_number_key(company) is not None:
    return company
  return settings if settings is not None else company


@dataclass(frozen=True, slots=True)
class OrgNumberReadFailed:
  """resolveOrgNumberChange's {kind: 'error', error}: the company row could not be read (fails closed)."""

  error: BaseException
  kind: str = "error"


async def resolve_org_number_change(
  session: AsyncSession, company_id: UUID | str, incoming: str | None, settings: dict[str, Any] | None
) -> OrgNumberChange | OrgNumberReadFailed:
  """What writing `incoming` as the company's org number does, under the one rule in api.companies.org_number_rule,
  reading the stored copies it needs. The company row is read only when the settings copy does not already decide it
  (no change, or a valid number there). `settings` is the company_settings row the caller already holds; its
  entity_type leads, the company row's stands in for legacy rows without one. A failed read fails closed."""
  stored = (settings or {}).get("org_number")
  stored_settings = stored if isinstance(stored, str) else None
  entity_type = (settings or {}).get("entity_type")
  settings_only = decide_org_number_change(incoming=incoming, stored_settings=stored_settings, stored_company=None, entity_type=entity_type)
  if settings_only.kind == "unchanged" or normalize_org_number(stored_settings) is not None:
    return settings_only

  try:
    async with session.begin_nested():
      row = (await session.execute(text("SELECT org_number, entity_type FROM companies WHERE id = CAST(:c AS uuid)"), {"c": str(company_id)})).one_or_none()
  except SQLAlchemyError as e:
    return OrgNumberReadFailed(error=e)
  return decide_org_number_change(
    incoming=incoming,
    stored_settings=stored_settings,
    stored_company=row.org_number if row is not None else None,
    entity_type=entity_type or (row.entity_type if row is not None else None),
  )
