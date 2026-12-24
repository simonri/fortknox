"""Port of src/app/api/payments/orders/status/cron/__tests__/route.test.ts (4): the body of the payment status cron
(api.transactions.jobs.run_payment_orders_status), its three passes faked as the TS mocked them. The cron secret case has
no counterpart (PLAN 4.5: an actor, no HTTP route). The connector's timeout is the 30 s of
src/lib/payments/initiation/connect.ts, the run's limit the 300 s the schedule gives it."""

import time
from typing import Any

import pytest
from api.events.cron.schedule import scheduled_job_for
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.transactions import jobs
from api.transactions.payments import order_outcome_notify, order_sync, order_verification_sweep

pytestmark = pytest.mark.asyncio

PAYMENTS_CONNECT_TIMEOUT_MS = 30_000


class Passes:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.sync, self.mails, self.sweep = AsyncSpy({"checked": 0}), AsyncSpy({"considered": 0}), AsyncSpy({"considered": 0})
    monkeypatch.setattr(order_sync, "sync_payment_order_statuses", self.sync)
    monkeypatch.setattr(order_outcome_notify, "notify_failed_payments", self.mails)
    monkeypatch.setattr(order_verification_sweep, "sweep_payment_verifications", self.sweep)


@pytest.fixture
def passes(monkeypatch: pytest.MonkeyPatch) -> Passes:
  return Passes(monkeypatch)


async def test_runs_the_status_sync_then_the_mails_then_the_sweep_and_returns_every_summary(passes: Passes) -> None:
  summary = {"checked": 3, "moved": 1, "markedUnknown": 0, "released": 0, "abandoned": 1, "cancelledForClosedInvoice": 1, "errors": 0}
  mails = {"considered": 1, "mailed": 2, "notified": 2, "claimRefused": 0, "errors": 0}
  verifications = {"considered": 2, "refreshed": 2, "renewalDue": 1, "skipped": {"doorClosed": 0, "noOrgNumber": 0}, "deferred": 0, "errors": 0}
  passes.sync.answer, passes.mails.answer, passes.sweep.answer = summary, mails, verifications
  assert await jobs.run_payment_orders_status() == {**summary, "failedPaymentMails": mails, "verifications": verifications}
  # Every pass writes through the same session factory.
  assert passes.sync.last[0] is passes.mails.last[0] is passes.sweep.last[0] is jobs.AsyncSessionMaker


async def test_gives_each_pass_a_budget_inside_the_run_counted_from_its_start_with_room_for_the_slowest_bank_call(passes: Passes) -> None:
  # The run's start is rounded to the millisecond.
  before = time.time() * 1000 - 1
  await jobs.run_payment_orders_status()
  after = time.time() * 1000 + 1
  sync_budget, debit_budget = passes.sync.last[2], passes.sync.last[3]
  sweep_budget = passes.sweep.last[3]
  job = scheduled_job_for("/api/payments/orders/status/cron")
  assert job is not None
  # The status sync may start a read and the cancel after it (30 s each) at its last moment.
  assert before + 180_000 <= sync_budget.deadline <= after + 180_000
  assert before + 240_000 <= sweep_budget.deadline <= after + 240_000
  assert sweep_budget.deadline + PAYMENTS_CONNECT_TIMEOUT_MS < before + job.max_duration_seconds * 1000
  assert sync_budget.deadline + 2 * PAYMENTS_CONNECT_TIMEOUT_MS < sweep_budget.deadline + 1
  # The debit sweeps call no bank: they may start rows after the reads stop, and end before the verification sweep's last call.
  assert sync_budget.deadline < debit_budget.deadline < sweep_budget.deadline


async def test_keeps_the_statuses_and_runs_the_verification_sweep_when_the_mails_cannot_run(passes: Passes) -> None:
  passes.sync.answer = {"checked": 1, "moved": 1}
  passes.mails.answer = RuntimeError("notification_log unreachable")
  result: dict[str, Any] = await jobs.run_payment_orders_status()
  assert result == {"checked": 1, "moved": 1, "failedPaymentMails": {"error": True}, "verifications": {"considered": 0}}
