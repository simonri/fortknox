"""The queries of Hem that no other module's service answers (src/app/(dashboard)/page.tsx, hem-sections.tsx
and hem-first-thing-section.tsx).

`attempt`ed reads answer (value, error), supabase-js's `{ data, error }`: the caller decides what a failed read means.
A count whose error the TS dropped reads as 0.
"""

from typing import Any
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.deadlines.open import OPEN_DEADLINES_SQL
from api.reconciliation.db import attempt, guarded, one, rows

type Row = dict[str, Any]


class HemRepository:
  def __init__(self, session: AsyncSession, company_id: UUID, user_id: UUID) -> None:
    self._session = session
    self._params = {"c": company_id, "u": user_id}

  async def _one(self, sql: str, **params: Any) -> tuple[Row | None, DBAPIError | None]:
    return await attempt(self._session, lambda: one(self._session, sql, {**self._params, **params}))

  async def _count(self, sql: str) -> int:
    row = await guarded(self._session, lambda: one(self._session, sql, self._params), None)
    return row["n"] if row else 0

  async def byra_roles(self) -> list[str]:
    """The user's roles in byrå teams, any number of them."""
    found = await guarded(
      self._session,
      lambda: rows(
        self._session,
        "SELECT tm.role FROM team_members tm JOIN teams t ON t.id = tm.team_id WHERE tm.user_id = :u AND t.kind = 'byra'",
        self._params,
      ),
      [],
    )
    return [row["role"] for row in found]

  async def setup_settings(self) -> tuple[Row | None, DBAPIError | None]:
    return await self._one(
      """SELECT onboarding_complete, initial_setup_path, initial_setup_completed_at, initial_setup_dismissed_at, vat_registered, moms_period
         FROM company_settings WHERE company_id = :c"""
    )

  async def skatteverket_connections(self, *, active_only: bool) -> int:
    """Skatteverket connections are per (user, company): on user_id alone a connection on ANY of the user's companies
    would hide the connect nudge on all of them."""
    only = " AND status = 'active'" if active_only else ""
    return await self._count(f"SELECT count(*) AS n FROM skatteverket_tokens WHERE user_id = :u AND company_id = :c{only}")

  async def membership(self) -> Row | None:
    """The user's role in the company, when the company was created, and whether it is the demo company."""
    row, _ = await self._one(
      """SELECT cm.role, c.created_at, COALESCE(s.is_sandbox, false) AS is_sandbox
         FROM company_members cm JOIN companies c ON c.id = cm.company_id LEFT JOIN company_settings s ON s.company_id = c.id
         WHERE cm.user_id = :u AND cm.company_id = :c"""
    )
    return row

  async def customer_count(self) -> int:
    return await self._count("SELECT count(*) AS n FROM customers WHERE company_id = :c")

  async def invoice_count(self) -> int:
    return await self._count("SELECT count(*) AS n FROM invoices WHERE company_id = :c")

  async def next_vat_due_date(self, today: str) -> str | None:
    """The next upcoming momsdeklaration. Rows are system-generated per company settings; dismissed rows are excluded
    everywhere deadlines are listed, so here too."""
    row, _ = await self._one(
      f"""SELECT due_date FROM deadlines
          WHERE company_id = :c AND tax_deadline_type IN ('moms_monthly', 'moms_quarterly', 'moms_yearly')
            AND {OPEN_DEADLINES_SQL} AND due_date >= CAST(CAST(:today AS text) AS date)
          ORDER BY due_date ASC LIMIT 1""",
      today=today,
    )
    return row["due_date"] if row else None

  async def next_deadline(self, today: str) -> Row | None:
    """The next open deadline from today on. A failed read is no deadline to show."""
    row, _ = await self._one(
      f"""SELECT title, due_date FROM deadlines
          WHERE company_id = :c AND {OPEN_DEADLINES_SQL} AND due_date >= CAST(CAST(:today AS text) AS date)
          ORDER BY due_date ASC LIMIT 1""",
      today=today,
    )
    return row

  async def latest_file_sweep(self) -> Any:
    """The latest bank-file SIE sweep (PSD2 sync stamps bank_connections.last_sie_sweep instead)."""
    row, _ = await self._one("SELECT sie_sweep FROM bank_file_imports WHERE company_id = :c AND sie_sweep IS NOT NULL ORDER BY created_at DESC LIMIT 1")
    return row["sie_sweep"] if row else None

  async def has_document_from(self, upload_sources: tuple[str, ...]) -> bool:
    row, _ = await self._one(
      "SELECT id FROM document_attachments WHERE company_id = :c AND upload_source = ANY (CAST(:sources AS text[])) LIMIT 1", sources=list(upload_sources)
    )
    return row is not None

  async def ui_state(self) -> Any:
    row, _ = await self._one("SELECT ui_state FROM user_preferences WHERE user_id = :u")
    return row["ui_state"] if row else None

  async def first_posted_entry(self) -> tuple[Row | None, DBAPIError | None]:
    """Whether the company has one posted entry: asked as "is there one", never "how many", which would walk every
    verifikat of the company on each Hem load."""
    return await self._one("SELECT id FROM journal_entries WHERE company_id = :c AND status IN ('posted', 'reversed') LIMIT 1")
