"""Port of `append_register_repair_changed(p_company_id, p_provider, p_cards)` (migration 20261112192903, crm#1436), a
function whose db_objects row is platform's (python_service).

The imported-register repair cron records each card it changes as it writes it, so a run that is ended keeps its
trail. The cards are appended in one statement, so concurrent runs cannot lose each other's; the row is created when the
company has none yet, and the cron's own progress write (cursor, outcome, counts) never touches `changed`.

The function was granted to the service role only. Every Fortknox caller is the trusted server path (PLAN 4.1 step 4).
"""

import json
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class RegisterRepairRpcError(Exception):
  """The function's RAISE EXCEPTION: its message, SQLSTATE P0001."""

  def __init__(self, message: str, code: str = "P0001") -> None:
    super().__init__(message)
    self.message = message
    self.code = code
    self.sqlstate = code


_APPEND = text("""
  INSERT INTO register_repair_progress AS p (company_id, provider, changed)
  VALUES (:c, :provider, CAST(:cards AS jsonb))
  ON CONFLICT (company_id, provider) DO UPDATE SET changed = p.changed || excluded.changed
""")


async def append_register_repair_changed(session: AsyncSession, company_id: UUID | str, provider: str, cards: Any) -> None:
  """Append `cards` (a JSON array of changed cards) to the company's trail for `provider`."""
  if not isinstance(cards, list):
    raise RegisterRepairRpcError("REGISTER_REPAIR_CARDS_NOT_AN_ARRAY")
  await session.execute(_APPEND, {"c": str(company_id), "provider": provider, "cards": json.dumps(cards)})
