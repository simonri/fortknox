"""Stubs (PLAN 4.10): the ledger_tagset_days build machinery (db_objects: reports, python_service), run by the
ledger-account-days build cron (placeholder actor reports.ledger_account_days_build); reports ports them with that
route."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def build_ledger_tagset_days(session: AsyncSession, company_id: UUID) -> None:
  """Rebuild the company's ledger_tagset_days from its journal and list it in ledger_tagset_days_companies."""
  raise PortStub("function:build_ledger_tagset_days")


async def compact_ledger_tagset_days(session: AsyncSession, company_id: UUID) -> None:
  """Fold the company's writer slots into slot 0; the sums stay the same."""
  raise PortStub("function:compact_ledger_tagset_days")


async def ledger_tagset_days_ready(session: AsyncSession, company_id: UUID) -> bool:
  """Whether the company is listed in ledger_tagset_days_companies (its rows are complete)."""
  raise PortStub("function:ledger_tagset_days_ready")


async def ledger_tagset_days_pending(session: AsyncSession, limit: int) -> list[UUID]:
  """Companies the build cron has not reached yet, at most `limit`."""
  raise PortStub("function:ledger_tagset_days_pending")


async def ledger_tagset_days_unfolded(session: AsyncSession, limit: int) -> list[UUID]:
  """Companies with rows outside slot 0, for the compaction cron, at most `limit`."""
  raise PortStub("function:ledger_tagset_days_unfolded")
