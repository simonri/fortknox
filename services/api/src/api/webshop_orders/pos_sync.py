"""Reading a till's closed business days through Connect (src/lib/pos-sales/sync.ts).

Stub (PLAN 4.10): webshops.api.07 ports the file. Needed by webshops.api.06 (the cron, the first fetch after a connect, and
pos_service).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.logging import Logger
from api.webshop_orders.pos_connect_client import PosConnectDeps
from api.webshop_orders.pos_settings import PosSalesSettings

type PosSyncStatus = Literal["synced", "locked", "inactive", "failed"]


@dataclass(slots=True)
class PosSyncResult:
  connection_id: str
  status: PosSyncStatus
  fetched: list[str] = field(default_factory=list)
  """Business days fetched in this run."""
  changed: list[str] = field(default_factory=list)
  """Days whose stored content changed (new, or a different answer)."""
  changed_after_booking: list[str] = field(default_factory=list)
  """Booked days a fetch answered differently."""
  error_code: str | None = None
  retryable: bool | None = None
  stopped_early: bool = False
  """The caller's deadline stopped the run before its plan was done; the next run takes the rest."""


async def sync_pos_connection(
  session: AsyncSession,
  connection_id: UUID | str,
  *,
  log: Logger,
  now: datetime | None = None,
  dates: Sequence[str] | None = None,
  max_calls: int | None = None,
  connect: PosConnectDeps | None = None,
  deadline_ms: int | None = None,
) -> PosSyncResult:
  """syncPosConnection. `dates`: these closed days only (a person's "Hämta"), otherwise the plan. `deadline_ms` (epoch ms) is
  checked before each day is fetched; a stopped run releases the lease with what it fetched."""
  raise PortStub("src/lib/pos-sales/sync.ts:syncPosConnection")


async def reevaluate_pos_days(session: AsyncSession, connection_id: UUID | str, settings: PosSalesSettings | Mapping[str, Any]) -> int:
  """reevaluatePosDays: the unbooked days of the connection judged again under new settings; how many changed."""
  raise PortStub("src/lib/pos-sales/sync.ts:reevaluatePosDays")
