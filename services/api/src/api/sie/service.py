"""SIE services. Stubs for the parts other modules need before import_export ports src/lib/import (PLAN 4.10)."""

from collections.abc import Awaitable, Callable
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def with_sie_period_read[T](session: AsyncSession, company_id: UUID, purpose: Literal["report_export"], fn: Callable[[], Awaitable[T]]) -> T:
  """Run `fn` under a ledger read lease: refused with 409 while the company has an unfinished SIE import, and the
  lease is checked to still hold before the result is returned (begin/finish_sie_period_read)."""
  raise PortStub("src/lib/import/sie-period-read.ts:withSIEPeriodRead")


async def mark_entry_as_opening_balance(session: AsyncSession, company_id: UUID, entry_id: UUID) -> dict[str, Any]:
  """The `mark_entry_as_opening_balance(p_company_id, p_entry_id)` RPC (db_objects: import_export, python_service):
  marks a posted manual IB verifikat as the period's opening balance. A signed-in caller that is not a member of the
  company is refused with sqlstate 42501 before any work; the trusted server path (no user) skips that guard and then
  fails on the domain checks (e.g. 'Journal entry not found' for another company's entry)."""
  raise PortStub("function:mark_entry_as_opening_balance")


async def preview_opening_balance_split(session: AsyncSession, company_id: UUID, user_id: UUID, *, fiscal_period_id: UUID) -> dict[str, Any]:
  """The "Dela upp IB per projekt" preview (issue #3313): the IB verifikat's accounts whose previous-year object balances
  (compute_object_closing_balances) would split per accumulating dimension. {ok: True, data: {journal_entry_id,
  source_fiscal_period_id, source_period_closed, accumulating_dimensions, accounts_to_change, can_apply, blocked,
  unresolved_dimensions, dimension_values, fingerprint, ...}} or {ok: False, code, ...}."""
  raise PortStub("src/lib/import/opening-balance/split-per-project.ts:previewOpeningBalanceSplit")


async def split_opening_balances_per_project(
  session: AsyncSession, company_id: UUID, user_id: UUID, *, fiscal_period_id: UUID, expected_fingerprint: str | None = None
) -> dict[str, Any]:
  """Split the IB verifikat in place through the bookkeeping engine's inline rättelse
  (api.bookkeeping.service.correct_entry_lines_inline, at most 100 new lines per call). {ok: True, data: {applied,
  accounts_changed, journal_entry_id, lines_struck, lines_added}} or {ok: False, code: 'OB_SPLIT_PERIOD_LOCKED' |
  'OB_SPLIT_FAILED' | ..., details, partialPostedIds}."""
  raise PortStub("src/lib/import/opening-balance/split-per-project.ts:splitOpeningBalancesPerProject")


async def start_sie_import_job(
  session: AsyncSession,
  company_id: UUID,
  actor: UUID,
  period_id: UUID,
  filename: str,
  file_hash: str,
  manifest: dict[str, Any],
  supersedes_import_id: UUID | None = None,
) -> dict[str, Any]:
  """The `start_sie_import_job(p_company_id, p_actor, p_period_id, p_filename, p_file_hash, p_manifest,
  p_supersedes_import_id)` RPC (db_objects: import_export, python_service): admit an SIE import job and take the
  period's exclusive execution hold; returns the new sie_imports row. Refused with SQLSTATE 55000 while a report read
  lease holds the period; under a lock_timeout it fails with 55P03 behind an uncommitted observer of the period."""
  raise PortStub("function:start_sie_import_job")


async def acquire_sie_period_read(session: AsyncSession, company_id: UUID, purpose: str) -> UUID:
  """The `acquire_sie_period_read(p_company_id, p_purpose)` RPC (db_objects: import_export, python_service): take a
  report read lease on the company's SIE periods and return its token. Under a lock_timeout it fails with 55P03
  behind an uncommitted import hold."""
  raise PortStub("function:acquire_sie_period_read")


async def finish_sie_period_read(session: AsyncSession, company_id: UUID, token: UUID, require_valid: bool = True) -> None:
  """The `finish_sie_period_read(p_company_id, p_token, p_require_valid)` RPC (db_objects: import_export,
  python_service): release a report read lease."""
  raise PortStub("function:finish_sie_period_read")
