"""The company's org number (port of src/lib/company/org-number.ts; effectiveOrgNumber ported early by
tenancy.delta.06 for the byrå overview, resolveOrgNumberChange by tenancy.delta.07 for the settings save, the rest by
tenancy.api.06).

The company keeps two copies: company_settings.org_number, the maintained value, and companies.org_number, the
onboarding snapshot and the duplicate-company guard. The settings copy leads.
"""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.invariants.org_number import normalize_org_number, org_number_key, to_redovisare12
from api.companies.company_helpers import _same_org_number as same_org_number
from api.companies.entity_type import resolve_company_entity_type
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
class StoredIdentity:
  org_number: str | None
  entity_type: Any


async def _read_row(session: AsyncSession, sql: str, company_id: UUID | str) -> dict[str, Any] | None:
  """One identity row (org_number, entity_type), or None. A failed read raises: not knowing is not "no number"."""
  async with session.begin_nested():
    row = (await session.execute(text(sql), {"c": str(company_id)})).mappings().one_or_none()
  return dict(row) if row is not None else None


async def _read_company_identity(session: AsyncSession, company_id: UUID | str) -> dict[str, Any] | None:
  return await _read_row(session, "SELECT org_number, entity_type FROM companies WHERE id = CAST(:c AS uuid)", company_id)


async def _read_settings_identity(session: AsyncSession, company_id: UUID | str) -> dict[str, Any] | None:
  return await _read_row(session, "SELECT org_number, entity_type FROM company_settings WHERE company_id = CAST(:c AS uuid)", company_id)


async def company_identity_from(session: AsyncSession, company_id: UUID | str, settings: dict[str, Any] | None) -> StoredIdentity:
  """The number and the legal form a filing carries, from the company_settings row in hand. The company row is read
  only when that row does not decide them. A failed read raises: not knowing is not "no number"."""
  settings_org = (settings or {}).get("org_number")
  settings_form = (settings or {}).get("entity_type")
  if org_number_key(settings_org) is not None and settings_form:
    return StoredIdentity(org_number=effective_org_number(settings_org, None), entity_type=settings_form)
  company = await _read_company_identity(session, company_id) or {}
  return StoredIdentity(org_number=effective_org_number(settings_org, company.get("org_number")), entity_type=settings_form or company.get("entity_type"))


async def read_company_org_number(session: AsyncSession, company_id: UUID | str) -> str | None:
  """effective_org_number read from the database. A failed read raises."""
  settings = await _read_settings_identity(session, company_id)
  settings_org = (settings or {}).get("org_number")
  if org_number_key(settings_org) is not None:
    return effective_org_number(settings_org, None)
  return (await company_identity_from(session, company_id, settings)).org_number


async def company_org_number(session: AsyncSession, company_id: UUID | str) -> str | None:
  """The company's organisationsnummer as Accounted Connect's contract carries it (AIS party, payments party, POS: 10
  digits, no separator), or None when the company has none that reads as one.

  Every bank call (AIS consent and reads, payments, the bankgiro lookup) and the POS connection read the number here,
  so a stored form the contract would refuse never leaves the installation as a contract error."""
  return org_number_key(await read_company_org_number(session, company_id))


async def company_redovisare(session: AsyncSession, company_id: UUID | str) -> str | None:
  """The company's 12-digit identity on a Skatteverket call, or None when it has no number: read_company_org_number
  through the one conversion, under the company's legal form."""
  identity = await company_identity_from(session, company_id, await _read_settings_identity(session, company_id))
  if not identity.org_number:
    return None
  return to_redovisare12(identity.org_number, await resolve_company_entity_type(session, company_id, identity.entity_type))


def bank_file_id_org(company_value: str | None, key: str | None) -> str:
  """The org part of a bank file's message id. The bank's duplicate check keys on the id and a re-download has to
  stay the same message, so the id keeps what every file so far has carried: the company row's digits as written,
  twelve of them where the row holds twelve. A company with nothing on that row takes the key. An id, not an
  identity: nothing reads it back."""
  return "".join(ch for ch in (company_value or "") if ch in "0123456789") or (key or "")


@dataclass(frozen=True, slots=True)
class SourceOrgNumberCheck:
  # The source's number as written, or None when it names none.
  file_org_number: str | None
  # The company's number as stored, or None when it has none.
  company_org_number: str | None
  # True only when both are present and denote different numbers.
  mismatch: bool


def compare_source_org_number(file_org: str | None, company_org: str | None) -> SourceOrgNumberCheck:
  """The one comparison every wrong-company check uses: the SIE doors (dashboard preview, onboarding step, MCP
  preflight, the submit gate in submitSIEJob), the skattekonto file and provider connect.

  Through sameOrgNumber, so 556677-8899, 5566778899 and the century form 16556677-8899 (or 19... for an enskild
  firma's personnummer) are one number. A side without a number is not evidence of anything: #ORGNR is optional in
  SIE 4 and a company may lack one in both copies, so that source passes."""
  file_org_number = (file_org or "").strip() or None
  company_org_number = (company_org or "").strip() or None
  mismatch = file_org_number is not None and company_org_number is not None and not same_org_number(file_org_number, company_org_number)
  return SourceOrgNumberCheck(file_org_number=file_org_number, company_org_number=company_org_number, mismatch=mismatch)


async def check_source_org_number(session: AsyncSession, company_id: UUID | str, file_org: str | None) -> SourceOrgNumberCheck:
  """compare_source_org_number against the company's number."""
  # Nothing to compare: skip the read.
  if not (file_org or "").strip():
    return compare_source_org_number(None, None)
  return compare_source_org_number(file_org, await read_company_org_number(session, company_id))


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
