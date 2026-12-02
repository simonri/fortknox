"""Changing the K2/K3 framework of a räkenskapsår (port of src/lib/company/accounting-framework-change.ts, ported
early by tenancy.delta.01 for PATCH /company/current).

One rule for every door, applied by set_fiscal_period_framework (api.bookkeeping.fiscal_period_frameworks) so no door
can skip it: BFNAR 2012:4 punkt 2 and 3, judged against the previous årsredovisning's framework, on an open year only.
The legal form is checked here as well, from its profile: only a form that offers K3 can carry it. The change
cascades to the later years that only followed this one, the company default follows the latest year, and every
change emits `company.accounting_framework_changed`.
"""

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.fiscal_period_frameworks import set_fiscal_period_framework
from api.common.dates import today_iso_stockholm
from api.common.refusal import coded_refusal
from api.common.zod import js_trim
from api.companies.accounting_framework import list_fiscal_years, pick_current_fiscal_year
from api.companies.entity_type import is_entity_type, supports_accounting_framework
from api.events import bus as events
from api.events.types import CompanyAccountingFrameworkChanged, event

type AccountingFramework = Literal["k2", "k3"]


@dataclass(frozen=True, slots=True)
class AccountingFrameworkChangeInput:
  framework: AccountingFramework
  # The year to change; None means the year running today.
  fiscal_period_id: UUID | None = None
  # BFNAR 2012:4 punkt 3: why the company leaves K3 for K2 (required then).
  change_reason: str | None = None
  # Whether the company applied a K2 regelverk before (asked when Fortknox cannot tell).
  previously_applied_k2: bool | None = None
  # The reasons are särskilda skäl, not tax reasons (required after earlier K2).
  special_reasons_confirmed: bool | None = None
  # The framework the previous årsredovisning was prepared under ('none': no previous årsredovisning), asked when no
  # reliable record of it exists and the year leaves K3 for K2.
  previous_year_framework: Literal["k2", "k3", "none"] | None = None


@dataclass(frozen=True, slots=True)
class AccountingFrameworkChangeResult:
  # None when the company has no fiscal year yet: only the default changed.
  fiscal_period_id: str | None
  framework: AccountingFramework
  previous_framework: AccountingFramework | None
  changed: bool
  k3_to_k2: bool
  cascaded_period_ids: list[str]
  company_framework: AccountingFramework
  dry_run: bool

  def to_json(self) -> dict[str, object]:
    return {
      "fiscal_period_id": self.fiscal_period_id,
      "framework": self.framework,
      "previous_framework": self.previous_framework,
      "changed": self.changed,
      "k3_to_k2": self.k3_to_k2,
      "cascaded_period_ids": self.cascaded_period_ids,
      "company_framework": self.company_framework,
      "dry_run": self.dry_run,
    }


# Refusal codes of set_fiscal_period_framework, with their structured-error codes.
RPC_CODES: dict[str, str] = {
  "FRAMEWORK_FORBIDDEN": "ACCOUNTING_FRAMEWORK_FORBIDDEN",
  "FRAMEWORK_INVALID": "VALIDATION_ERROR",
  "FRAMEWORK_FORM_UNSUPPORTED": "ACCOUNTING_FRAMEWORK_FORM_UNSUPPORTED",
  "FRAMEWORK_K2_NOT_ALLOWED": "ACCOUNTING_FRAMEWORK_K2_NOT_ALLOWED",
  "FRAMEWORK_PREVIOUS_YEAR_UNKNOWN": "ACCOUNTING_FRAMEWORK_PREVIOUS_YEAR_UNKNOWN",
  "FRAMEWORK_PERIOD_NOT_FOUND": "ACCOUNTING_FRAMEWORK_PERIOD_NOT_FOUND",
  "FRAMEWORK_PERIOD_CLOSED": "ACCOUNTING_FRAMEWORK_PERIOD_CLOSED",
  "FRAMEWORK_REPORT_LOCKED": "ACCOUNTING_FRAMEWORK_REPORT_LOCKED",
  "FRAMEWORK_REASON_REQUIRED": "ACCOUNTING_FRAMEWORK_REASON_REQUIRED",
  "FRAMEWORK_PREVIOUS_K2_UNKNOWN": "ACCOUNTING_FRAMEWORK_PREVIOUS_K2_UNKNOWN",
  "FRAMEWORK_SPECIAL_REASONS_REQUIRED": "ACCOUNTING_FRAMEWORK_SPECIAL_REASONS_REQUIRED",
}


async def change_accounting_framework(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  change: AccountingFrameworkChangeInput,
  *,
  dry_run: bool = False,
  today_iso: str | None = None,
) -> AccountingFrameworkChangeResult:
  """Change the framework of one year (or of the current one). Raises a coded refusal (ACCOUNTING_FRAMEWORK_*) the
  doors turn into the canonical error envelope."""
  company = (await session.execute(text("SELECT entity_type, accounting_framework FROM companies WHERE id = :c"), {"c": company_id})).one_or_none()
  if company is None:
    raise coded_refusal("ACCOUNTING_FRAMEWORK_PERIOD_NOT_FOUND", "Company not found.")
  if change.framework == "k3" and not (is_entity_type(company.entity_type) and supports_accounting_framework(company.entity_type, "K3")):
    raise coded_refusal("ACCOUNTING_FRAMEWORK_FORM_UNSUPPORTED", "K3 (BFNAR 2012:1) is not offered for this legal form.")

  fiscal_period_id = change.fiscal_period_id
  if fiscal_period_id is None:
    year = pick_current_fiscal_year(await list_fiscal_years(session, company_id), today_iso or today_iso_stockholm())
    fiscal_period_id = year.id if year is not None else None

  # No fiscal year yet (onboarding): the company default is the only value, and the first year will follow it. There
  # is no årsredovisning to protect.
  if fiscal_period_id is None:
    previous: AccountingFramework = company.accounting_framework or "k2"
    if not dry_run and previous != change.framework:
      await session.execute(text("UPDATE companies SET accounting_framework = :f WHERE id = :c"), {"f": change.framework, "c": company_id})
      await events.event_bus.emit(
        event(
          CompanyAccountingFrameworkChanged(
            company_id=company_id,
            user_id=user_id,
            fiscal_period_id=None,
            framework=change.framework,
            previous_framework=previous,
            cascaded_period_ids=[],
            k3_to_k2=False,
          )
        ),
        session=session,
      )
    return AccountingFrameworkChangeResult(
      fiscal_period_id=None,
      framework=change.framework,
      previous_framework=previous,
      changed=previous != change.framework,
      k3_to_k2=False,
      cascaded_period_ids=[],
      company_framework=change.framework,
      dry_run=dry_run,
    )

  result = await set_fiscal_period_framework(
    session,
    company_id=company_id,
    fiscal_period_id=fiscal_period_id,
    framework=change.framework,
    change_reason=js_trim(change.change_reason or "") or None,
    previously_applied_k2=change.previously_applied_k2,
    special_reasons_confirmed=change.special_reasons_confirmed,
    user_id=user_id,
    dry_run=dry_run,
    previous_year_framework=change.previous_year_framework,
  )
  if not result.get("ok"):
    code = RPC_CODES.get(result.get("code") or "", "UNKNOWN_ERROR")
    raise coded_refusal(code, f"The framework change was refused ({result.get('code') or 'no code'}).")

  change_result = AccountingFrameworkChangeResult(
    fiscal_period_id=str(fiscal_period_id),
    framework=result.get("framework") or change.framework,
    previous_framework=result.get("previous_framework"),
    changed=bool(result.get("changed")),
    k3_to_k2=bool(result.get("k3_to_k2")),
    cascaded_period_ids=list(result.get("cascaded_period_ids") or []),
    company_framework=result.get("company_framework") or change.framework,
    dry_run=dry_run,
  )
  if not dry_run and (change_result.changed or change_result.cascaded_period_ids):
    await events.event_bus.emit(
      event(
        CompanyAccountingFrameworkChanged(
          company_id=company_id,
          user_id=user_id,
          fiscal_period_id=str(fiscal_period_id),
          framework=change_result.framework,
          previous_framework=change_result.previous_framework,
          cascaded_period_ids=change_result.cascaded_period_ids,
          k3_to_k2=change_result.k3_to_k2,
        )
      ),
      session=session,
    )
  return change_result
