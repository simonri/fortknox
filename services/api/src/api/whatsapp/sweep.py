"""The WhatsApp channel's per-minute crash recovery (src/extensions/general/whatsapp-inbox/lib/sweep.ts). Stub (PLAN
4.10) until channels.api.04 ports it: the summary and the entry point the `whatsapp.inbox_sweep` actor runs."""

from typing import TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


class SweepSummary(TypedDict):
  reclaimedReceived: int
  reclaimedProcessing: int
  erroredMaxAttempts: int
  finalizedAcks: int
  expiredQuestions: int
  clearedPins: int
  # Outbound rows with delivery_status='failed' created in the last 24h.
  outboundFailed24h: int
  # Parked rows with no open company question left to re-open them, re-opened and processed.
  reopenedOrphans: int
  # M18 notices resent after Meta refused the send.
  resentErrorNotices: int
  # Messages, acks and drains not started because the run's time was up: the next run finds them again.
  deferred: int
  # Passes that could not read their work or failed part-way: non-empty means the run did not do its job.
  failedPasses: list[str]


async def run_sweep(session: AsyncSession, *, deadline_at: float | None = None) -> SweepSummary:
  """Run one sweep pass. Never raises: a pass that fails is logged and named in `failedPasses`, and the passes after it
  still run. `deadline_at` (epoch ms) is when the run stops starting work."""
  raise PortStub("src/extensions/general/whatsapp-inbox/lib/sweep.ts:runSweep")
