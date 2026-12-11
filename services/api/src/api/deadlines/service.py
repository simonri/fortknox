"""Deadline services. Stubs for the parts other modules need before tax (deadlines) is ported (PLAN 4.10)."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

# src/lib/deadlines/status-engine.ts ACTION_NEEDED_THRESHOLD_DAYS (stub value copied verbatim; pinned by
# tests/tenancy/test_owner_value_stubs.py): a deadline this many days away or closer needs action.
ACTION_NEEDED_THRESHOLD_DAYS = 14


def days_until_deadline(due_date: str) -> int:
  """Whole days from today (local midnight) to the due date's midnight, rounded up (Math.ceil); negative when past."""
  raise PortStub("src/lib/deadlines/status-engine.ts:daysUntilDeadline")


def has_tax_relevant_fields(body: dict[str, Any]) -> bool:
  """Whether a settings body carries a key the tax deadline schedule derives from (TAX_RELEVANT_FIELDS)."""
  raise PortStub("src/lib/tax/deadline-generator.ts:hasTaxRelevantFields")


def should_regenerate_tax_deadlines(tax_fields_changed: bool, existing_system_deadline_count: int) -> bool:
  """Regenerate when a tax field changed or the company has no system tax deadlines (self-heal)."""
  raise PortStub("src/lib/tax/deadline-generator.ts:shouldRegenerateTaxDeadlines")


def to_deadline_settings(settings: dict[str, Any]) -> Any:
  """The CompanySettingsForDeadlines of a settings row; raises when the entity type is missing."""
  raise PortStub("src/lib/tax/deadline-generator.ts:toDeadlineSettings")


async def regenerate_tax_deadlines_for_user(session: AsyncSession, company_id: UUID, new_settings: Any) -> dict[str, int]:
  """Regenerate the system tax deadlines for this year and the next ({created, deleted}); completed rows survive."""
  raise PortStub("src/lib/tax/deadline-generator.ts:regenerateTaxDeadlinesForUser")


async def generate_tax_deadlines_for_user(session: AsyncSession, company_id: UUID | str, settings: Any) -> Any:
  raise PortStub("src/lib/tax/deadline-generator.ts:generateTaxDeadlinesForUser")
