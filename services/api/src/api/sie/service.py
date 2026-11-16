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


async def acknowledge_sie_opening_balance_review(
  session: AsyncSession, company_id: UUID, period_id: UUID, actor: UUID, review_token: str, expected_entry_id: str | None
) -> None:
  """The `acknowledge_sie_opening_balance_review(p_company_id, p_period_id, p_actor, p_review_token,
  p_expected_entry_id)` RPC (db_objects: import_export, python_service): an owner/admin confirms the manual review of a
  SIE import's opening balances for the period, against the exact review snapshot. Raises an error carrying the
  RPC's sqlstate (`sqlstate` attribute, or a DBAPIError's `orig.sqlstate`): 42501 not owner/admin, P0002 period not
  found, 40001/55000/55P03 the snapshot changed or an import holds the period."""
  raise PortStub("function:acknowledge_sie_opening_balance_review")


def is_valid_registry_code(code: str) -> bool:
  """src/lib/import/sie-object-balances.ts isValidRegistryCode: the dimension_values.code CHECK (1-40 chars, none of
  the characters `"{}`)."""
  raise PortStub("src/lib/import/sie-object-balances.ts:isValidRegistryCode")
