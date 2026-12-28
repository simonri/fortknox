"""The company, member and fiscal period rows the report routes read."""

from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message, pg_row
from api.common.db_error import db_error
from api.common.invariants.uuid import is_uuid
from api.invoices.rows import select_one


class ReportRepository:
  def __init__(self, session: AsyncSession) -> None:
    self.session = session

  async def company_settings(self, company_id: UUID | str) -> dict[str, Any] | None:
    return await select_one(self.session, "SELECT * FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)})

  async def company_name(self, company_id: UUID | str) -> str:
    """The company name of a download filename; empty when there are no settings."""
    row = await self.company_settings(company_id)
    return (row or {}).get("company_name") or ""

  async def company(self, company_id: UUID | str) -> dict[str, Any] | None:
    return await select_one(self.session, "SELECT name, org_number FROM companies WHERE id = CAST(:c AS uuid)", {"c": str(company_id)})

  async def fiscal_period(self, company_id: UUID | str, period_id: str) -> dict[str, Any] | None:
    """The period, or None when the company has none by that id (an id that is no uuid included)."""
    if not is_uuid(period_id):
      return None
    return await select_one(
      self.session,
      "SELECT * FROM fiscal_periods WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": period_id, "c": str(company_id)},
    )

  async def readable_fiscal_period(self, company_id: UUID | str, period_id: str) -> dict[str, Any] | None:
    """fiscal_period for the routes that threw the read's error: an id that is no uuid is a failure, not a stale year."""
    if not is_uuid(period_id):
      raise db_error({"message": f'invalid input syntax for type uuid: "{period_id}"', "code": "22P02"}, None)
    return await self.fiscal_period(company_id, period_id)

  async def customer(self, company_id: UUID | str, customer_id: str) -> dict[str, Any] | None:
    return await select_one(
      self.session,
      "SELECT id, name FROM customers WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": customer_id, "c": str(company_id)},
    )

  async def supplier(self, company_id: UUID | str, supplier_id: str) -> dict[str, Any] | None:
    return await select_one(
      self.session,
      "SELECT id, name FROM suppliers WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": supplier_id, "c": str(company_id)},
    )

  async def tax_adjustments(self, company_id: UUID | str, fiscal_period_id: str) -> list[dict[str, Any]]:
    """The year's saved skattemässiga justeringar. A failed read raises and is never read as none; the transaction stays usable."""
    try:
      async with self.session.begin_nested():
        rows = await self.session.execute(
          text("""
            SELECT source_key, adjustment_type, source, description, account_number, amount, included FROM fiscal_period_tax_adjustments
            WHERE company_id = CAST(:c AS uuid) AND fiscal_period_id = CAST(:p AS uuid)
          """),
          {"c": str(company_id), "p": str(fiscal_period_id)},
        )
    except DBAPIError as error:
      raise RuntimeError(f"Failed to load tax adjustments: {pg_error_message(error)}") from error
    return [dict(row) for row in rows.mappings()]

  async def account(self, company_id: UUID | str, account_number: str) -> dict[str, Any] | None:
    return await select_one(
      self.session,
      "SELECT account_number, account_name FROM chart_of_accounts WHERE company_id = CAST(:c AS uuid) AND account_number = :a",
      {"c": str(company_id), "a": account_number},
    )

  async def member_role(self, company_id: UUID | str, user_id: UUID | str) -> str | None:
    row = await select_one(
      self.session,
      "SELECT role FROM company_members WHERE company_id = CAST(:c AS uuid) AND user_id = CAST(:u AS uuid)",
      {"c": str(company_id), "u": str(user_id)},
    )
    return row["role"] if row else None


class VatSettlementRepository:
  """The rows the momsredovisning proposal reads. A read that fails raises naming what was read, and leaves the transaction
  usable: none of them may pass for an answer, since each one gates or dates a booking."""

  def __init__(self, session: AsyncSession, company_id: UUID | str) -> None:
    self.session = session
    self.company_id = str(company_id)

  async def _rows(self, what: str, sql: str, **params: Any) -> list[dict[str, Any]]:
    try:
      async with self.session.begin_nested():
        rows = (await self.session.execute(text(sql), {"c": self.company_id, **params})).mappings().all()
    except DBAPIError as error:
      raise RuntimeError(f"{what} failed: {pg_error_message(error)}") from error
    return [pg_row(row) for row in rows]

  async def locked_through(self) -> str | None:
    rows = await self._rows("settlement lock date lookup", "SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = CAST(:c AS uuid)")
    return rows[0]["bookkeeping_locked_through"] if rows else None

  async def fiscal_periods_ending_from(self, day: str) -> list[dict[str, Any]]:
    return await self._rows(
      "settlement fiscal period lookup",
      """
        SELECT period_start, period_end, is_closed, locked_at FROM fiscal_periods
        WHERE company_id = CAST(:c AS uuid) AND period_end >= :day ORDER BY period_start
      """,
      day=date.fromisoformat(day),
    )

  async def fiscal_period_holding(self, day: str) -> dict[str, Any] | None:
    rows = await self._rows(
      "fiscal period lookup",
      """
        SELECT id, period_start, period_end FROM fiscal_periods
        WHERE company_id = CAST(:c AS uuid) AND period_start <= :day AND period_end >= :day LIMIT 1
      """,
      day=date.fromisoformat(day),
    )
    return rows[0] if rows else None

  async def tagged_settlements(self, start: str, end: str) -> list[dict[str, Any]]:
    """The drafted and posted vat_settlement verifikat dated in the range, newest first. No limit: every posted one gates
    booking and is named (#3646), and a limit could leave one out behind drafts or other periods' settlements moved to the
    same first open day."""
    return await self._rows(
      "existing vat_settlement lookup",
      """
        SELECT id, status, entry_date, source_type, voucher_series, voucher_number, description FROM journal_entries
        WHERE company_id = CAST(:c AS uuid) AND source_type = 'vat_settlement' AND status IN ('draft', 'posted')
          AND entry_date BETWEEN :start AND :end
        ORDER BY entry_date DESC, id
      """,
      start=date.fromisoformat(start),
      end=date.fromisoformat(end),
    )

  async def posted_settlement_ids(self, start: str, end: str) -> list[str]:
    rows = await self._rows(
      "vat_settlement lookup",
      """
        SELECT id FROM journal_entries
        WHERE company_id = CAST(:c AS uuid) AND source_type = 'vat_settlement' AND status = 'posted' AND entry_date BETWEEN :start AND :end
      """,
      start=date.fromisoformat(start),
      end=date.fromisoformat(end),
    )
    return [row["id"] for row in rows]

  async def live_settlement_keyed(self, source_id: str) -> dict[str, Any] | None:
    """The drafted or posted settlement that holds a period's source_id."""
    rows = await self._rows(
      "vat settlement winner lookup",
      """
        SELECT id, voucher_series, voucher_number, entry_date FROM journal_entries
        WHERE company_id = CAST(:c AS uuid) AND source_type = 'vat_settlement' AND source_id = CAST(:source_id AS uuid)
          AND status IN ('draft', 'posted')
        LIMIT 1
      """,
      source_id=source_id,
    )
    return rows[0] if rows else None


class VatCloseCheckRepository:
  """The rows the VAT report and the close check read beside the declaration."""

  def __init__(self, session: AsyncSession, company_id: UUID | str) -> None:
    self.session = session
    self.company_id = str(company_id)

  async def _rows(self, sql: str, **params: Any) -> list[dict[str, Any]]:
    async with self.session.begin_nested():
      rows = (await self.session.execute(text(sql), {"c": self.company_id, **params})).mappings().all()
    return [pg_row(row) for row in rows]

  async def settings(self) -> dict[str, Any] | None:
    rows = await self._rows("""
      SELECT moms_period, vat_taxable_base_over_40m, entity_type, fiscal_year_start_month, vat_has_eu_trade, vat_filing_method, accounting_method
      FROM company_settings WHERE company_id = CAST(:c AS uuid)
    """)
    return rows[0] if rows else None

  async def tagged_settlements(self, start: str, end: str) -> list[dict[str, Any]]:
    """The booked vat_settlement verifikat dated in the range, stornerade ones included."""
    return await self._rows(
      """
        SELECT id, entry_date, source_type, voucher_series, voucher_number FROM journal_entries
        WHERE company_id = CAST(:c AS uuid) AND source_type = 'vat_settlement' AND status IN ('posted', 'reversed')
          AND entry_date BETWEEN :start AND :end
        ORDER BY id
      """,
      start=date.fromisoformat(start),
      end=date.fromisoformat(end),
    )

  async def count_unattested_supplier_invoices(self, start: str, end: str) -> int:
    rows = await self._rows(
      """
        SELECT count(*) AS n FROM supplier_invoices
        WHERE company_id = CAST(:c AS uuid) AND status = 'registered' AND invoice_date BETWEEN :start AND :end
      """,
      start=date.fromisoformat(start),
      end=date.fromisoformat(end),
    )
    return int(rows[0]["n"])

  async def last_import_date(self) -> str | None:
    """The day of the last imported verifikat."""
    rows = await self._rows("""
      SELECT max(entry_date) AS last FROM journal_entries
      WHERE company_id = CAST(:c AS uuid) AND source_type = 'import' AND status IN ('posted', 'reversed')
    """)
    return rows[0]["last"]
