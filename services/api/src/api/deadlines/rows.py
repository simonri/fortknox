"""The `deadlines` rows the API answers, as PostgREST's JSON carried them (`*` and `*, customer:customers(id, name)`)."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import DbResult, attempt
from api.bookkeeping.rows import pg_row
from api.invoices.overdue import OVERDUE_INVOICE_SQL
from api.models import Deadline

DEADLINE_COLUMNS = ", ".join(f"d.{c}::text AS {c}" if c == "due_time" else f"d.{c}" for c in Deadline.__table__.columns.keys())
"""Every column, `due_time` as its 'HH:MM:SS' text."""

DEADLINE_WITH_CUSTOMER_SQL = f"""
  SELECT {DEADLINE_COLUMNS}, c.id AS _customer_id, c.name AS _customer_name
    FROM deadlines d LEFT JOIN customers c ON c.id = d.customer_id
   WHERE d.company_id = CAST(CAST(:company_id AS text) AS uuid)"""
"""The company's deadlines with each one's customer; the caller appends its conditions."""


def deadline_with_customer(row: Mapping[str, Any]) -> dict[str, Any]:
  values = pg_row(row)
  customer_id, name = values.pop("_customer_id"), values.pop("_customer_name")
  return {**values, "customer": None if customer_id is None else {"id": customer_id, "name": name}}


async def read_deadline(session: AsyncSession, company_id: UUID | str, deadline_id: UUID | str, *, listed_only: bool = False) -> DbResult:
  """One deadline of the company with its customer (deadline_with_customer reads the row). `listed_only` leaves a
  dismissed one out."""
  dismissed = " AND d.dismissed_at IS NULL" if listed_only else ""
  return await attempt(
    session, f"{DEADLINE_WITH_CUSTOMER_SQL} AND d.id = CAST(CAST(:id AS text) AS uuid){dismissed}", {"company_id": str(company_id), "id": str(deadline_id)}
  )


_DEADLINE_LIST_PAGE_SQL = f"""
  SELECT {DEADLINE_COLUMNS},
    (SELECT json_build_object('name', c.name) FROM customers c WHERE c.id = d.customer_id) AS customer,
    (SELECT json_build_object('file_name', a.file_name) FROM document_attachments a
      WHERE a.id = d.source_document_id AND a.company_id = d.company_id) AS source_document
    FROM deadlines d
   WHERE d.company_id = CAST(CAST(:company_id AS text) AS uuid) AND d.dismissed_at IS NULL
   ORDER BY d.due_date, d.id"""

_OVERDUE_INVOICES_SQL = f"""
  SELECT due_date, total, total_sek, remaining_amount, currency
    FROM invoices
   WHERE company_id = CAST(CAST(:company_id AS text) AS uuid) AND {OVERDUE_INVOICE_SQL}
   ORDER BY id"""


async def read_deadline_page(session: AsyncSession, company_id: UUID | str, today: str) -> tuple[DbResult, DbResult]:
  """The Viktiga datum page's two reads: every deadline not dismissed, with its customer's name and the file it came
  from, and the overdue customer invoices its attention line sums."""
  params = {"company_id": str(company_id)}
  return await attempt(session, _DEADLINE_LIST_PAGE_SQL, params), await attempt(session, _OVERDUE_INVOICES_SQL, {**params, "today": today})
