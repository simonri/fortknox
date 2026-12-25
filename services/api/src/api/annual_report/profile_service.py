"""The annual report compliance profile as stored (src/lib/bokslut/arsredovisning/profile-service.ts).

A refused save raises the database's own error: `annual_report_profiles_parent_consistency` (23514) is a caller mistake, for
example setting `parent_group_size` on a row stored with `is_parent_company = false`, since a save writes only the fields it
sends."""

from collections.abc import Mapping
from typing import Any, cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.annual_report import repository
from api.annual_report.compliance_types import AnnualReportProfile, empty_annual_report_profile
from api.closing.rows import column_values
from api.common.db import current_db_context
from api.companies.permissions import caller_can_write_company
from api.models import closing as models
from api.parties.rpc import RpcError


def _profile(row: models.AnnualReportProfile) -> AnnualReportProfile:
  return cast(AnnualReportProfile, column_values(row, tuple(AnnualReportProfile.__annotations__)))


async def get_annual_report_profile(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> AnnualReportProfile:
  """The profile of a fiscal period, every question unanswered when none is saved."""
  row = await repository.profile(session, company_id, fiscal_period_id)
  return _profile(row) if row else empty_annual_report_profile(str(company_id), str(fiscal_period_id))


async def upsert_annual_report_profile(
  session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: UUID, answers: Mapping[str, Any]
) -> AnnualReportProfile:
  """Save the given answers, keyed as AnnualReportProfile. A company that is not a parent company has no group to answer for."""
  # The insert and update policies' role check: unlike the narratives, the table has no writer role trigger.
  context = current_db_context(session)
  if context is not None and context.user_id is not None and not await caller_can_write_company(session, company_id):
    raise RpcError('new row violates row-level security policy for table "annual_report_profiles"', "42501")
  values = {"company_id": company_id, "fiscal_period_id": fiscal_period_id, "user_id": user_id, **answers}
  if answers.get("is_parent_company") is False:
    values |= {"parent_group_size": None, "prepares_consolidated_accounts": None}
  return _profile(await repository.upsert_profile(session, values))
