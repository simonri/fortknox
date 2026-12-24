"""The `deadlines` rows the API answers, as PostgREST's JSON carried them (`*` and `*, customer:customers(id, name)`)."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import DbResult, attempt
from api.bookkeeping.rows import pg_row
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
