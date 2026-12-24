"""Whether an AGI redovisningsperiod's first declaration is filed (src/lib/deadlines/agi-period-filed.ts). Stub (PLAN
4.10) for salary.delta.05 (api.salary.agi.generate_declaration)."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


@dataclass(frozen=True, slots=True)
class AgiPeriodFiledRead:
  """`{ ok: true, filed } | { ok: false, error }`: `error` is None when the read succeeded."""

  filed: bool = False
  error: Any = None


async def agi_period_filed(
  session: AsyncSession, company_id: Any, *, period_year: int, period_month: int, declaration: Mapping[str, Any] | None
) -> AgiPeriodFiledRead:
  """agiPeriodFiled: True when Skatteverket's kvittens for the month is on record: a receipt status (AGI_RECEIPT_STATUSES)
  on `declaration` (the period's agi_declarations row as the caller read it, answered without a query), an
  agi_kvittenser row of the period, or a salary run paid out in the month with agi_submitted_at set. An unreadable
  answer is an error, never "not filed"."""
  raise PortStub("src/lib/deadlines/agi-period-filed.ts:agiPeriodFiled")
