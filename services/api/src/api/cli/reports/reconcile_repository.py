"""The reads of reports.script.01 beside the report generators' own. Every one is a SELECT."""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.cli.reports.reconcile_types import CompanyMeta, IbEntry, Period

_CHAIN_CHUNK = 100


class ReconcileRepository:
  def __init__(self, session: AsyncSession) -> None:
    self._session = session

  async def _rows(self, sql: str, **params: Any) -> list[dict[str, Any]]:
    return [pg_row(row) for row in (await self._session.execute(text(sql), params)).mappings()]

  async def companies(self, only: list[UUID] | None) -> list[CompanyMeta]:
    rows = await self._rows(
      """
      SELECT c.id, c.name, c.org_number, coalesce(c.entity_type::text, s.entity_type::text) AS entity_type, c.archived_at IS NOT NULL AS archived,
             coalesce(s.is_sandbox, false) AS sandbox,
             EXISTS (SELECT 1 FROM company_migration_resets r WHERE r.source_company_id = c.id) AS migration_reset_source,
             s.moms_period, s.vat_registered, s.accounting_method
      FROM companies c LEFT JOIN company_settings s ON s.company_id = c.id
      WHERE CAST(:only AS uuid[]) IS NULL OR c.id = ANY(CAST(:only AS uuid[]))
      ORDER BY c.id
      """,
      only=only,
    )
    return rows  # type: ignore[return-value]

  async def entry_count(self, company_id: str) -> int:
    return int(
      (
        await self._session.execute(
          text("SELECT count(*) FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND status IN ('posted', 'reversed')"), {"c": company_id}
        )
      ).scalar_one()
    )

  async def periods(self, company_id: str) -> list[Period]:
    return await self._rows(
      """
      SELECT id, name, period_start, period_end, is_closed, closed_externally, closing_entry_id, opening_balance_entry_id, previous_period_id
      FROM fiscal_periods WHERE company_id = CAST(:c AS uuid) ORDER BY period_start, id
      """,
      c=company_id,
    )

  async def ib_entries(self, company_id: str) -> list[IbEntry]:
    return await self._rows(
      """
      SELECT id, status, entry_date, fiscal_period_id FROM journal_entries
      WHERE company_id = CAST(:c AS uuid) AND source_type = 'opening_balance' ORDER BY id
      """,
      c=company_id,
    )

  async def ib_entry(self, company_id: str, entry_id: str) -> dict[str, Any] | None:
    rows = await self._rows(
      """
      SELECT id, entry_date, created_at, source_type, created_via, import_batch_id, status FROM journal_entries
      WHERE id = CAST(:e AS uuid) AND company_id = CAST(:c AS uuid)
      """,
      e=entry_id,
      c=company_id,
    )
    return rows[0] if rows else None

  async def booked_after(self, company_id: str, period_id: str, entry_id: str) -> bool:
    """Whether the period got a verifikat registered after `entry_id`."""
    return bool(
      (
        await self._session.execute(
          text("""
            SELECT EXISTS (
              SELECT 1 FROM journal_entries later JOIN journal_entries ob ON ob.id = CAST(:e AS uuid) AND ob.company_id = later.company_id
              WHERE later.company_id = CAST(:c AS uuid) AND later.fiscal_period_id = CAST(:p AS uuid) AND later.status IN ('posted', 'reversed')
                AND later.created_at > ob.created_at
            )
          """),
          {"c": company_id, "p": period_id, "e": entry_id},
        )
      ).scalar_one()
    )

  async def chain_children(self, company_id: str, ids: list[str]) -> list[dict[str, Any]]:
    """The company's entries that reverse or correct one of `ids` (one level), those that reverse first."""
    children: list[dict[str, Any]] = []
    for at in range(0, len(ids), _CHAIN_CHUNK):
      for link in ("reverses_id", "correction_of_id"):
        children += await self._rows(
          f"""
          SELECT id, status, entry_date, source_type, reverses_id, correction_of_id FROM journal_entries
          WHERE company_id = CAST(:c AS uuid) AND {link} = ANY(CAST(:ids AS uuid[]))
          """,
          c=company_id,
          ids=ids[at : at + _CHAIN_CHUNK],
        )
    return children

  async def kontantmetod_reversal_ids(self, company_id: str) -> set[str]:
    rows = await self._rows(
      """
      SELECT journal_entry_id FROM kontantmetod_cutoff_entries
      WHERE company_id = CAST(:c AS uuid) AND kind IN ('receivable_reversal', 'payable_reversal')
      """,
      c=company_id,
    )
    return {row["journal_entry_id"] for row in rows}

  async def posted_ids(self, company_id: str, ids: list[str]) -> set[str]:
    """Those of `ids` that are posted."""
    rows = await self._rows(
      "SELECT id FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) AND status = 'posted'", c=company_id, ids=ids
    )
    return {row["id"] for row in rows}
