"""The Open Payments bank sync run (src/lib/bank-feed/cron.ts, banking.api.10 part 2) and the nightly retry of
consents a bank did not end (src/lib/bank-feed/unended-consents.ts, banking.api.12).

Stubs (PLAN 4.10) for the actors of api.transactions.jobs."""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

type SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


async def run_open_payments_cron(sessions: SessionFactory, log: Any, *, started_at: float) -> dict[str, Any]:
  """runOpenPaymentsCron: removes abandoned consent attempts, expires consents that have run out and syncs the due
  connections; `{connector, staleAttemptsRemoved, expired, due, synced, failed, skipped}`. `started_at` is epoch
  milliseconds."""
  raise PortStub("src/lib/bank-feed/cron.ts:runOpenPaymentsCron")


async def run_unended_consent_cron(sessions: SessionFactory, log: Any) -> dict[str, Any]:
  """runUnendedConsentCron: `{skipped, reason?, held, attempted, ended, alreadyEnded, kept, busy, errored, deferred}`."""
  raise PortStub("src/lib/bank-feed/unended-consents.ts:runUnendedConsentCron")
