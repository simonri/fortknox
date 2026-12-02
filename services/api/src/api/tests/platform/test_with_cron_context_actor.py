"""Port of src/lib/api/__tests__/with-cron-context-actor.test.ts: every commit a cron job makes runs inside a 'cron'
actor scope labelled with the job, so commit_journal_entry stamps journal_entries.committed_actor_type = 'cron' and the
job name instead of NULL (and the audit_log COMMIT row stops defaulting to 'user').

with_cron_context opens the scope with lib/api/with-cron-context.ts at the pin (platform.delta.03, which adds
`cron_commit_actor`): those cases are behind_pin until then. The CRON_SECRET mock has no counterpart: a Fortknox cron is
a Dramatiq actor with no request to authenticate (PLAN 4.5).
"""

import asyncio
from typing import Any

import pytest
from api.bookkeeping.actor_context import CommitActor, get_actor, run_with_actor
from api.common import cron_context
from api.common.cron_context import CronContext, with_cron_context
from api.tests.port_manifest import behind_pin

CRON_CONTEXT_AT_PIN = behind_pin("files", "src/lib/api/with-cron-context.ts", "the cron commit actor scope")
ACTOR_CONTEXT_AT_PIN = behind_pin("files", "src/lib/bookkeeping/actor-context.ts", "default_commit_method")


class TestWithCronContextCommitActor:
  @CRON_CONTEXT_AT_PIN
  @pytest.mark.asyncio
  async def test_runs_the_handler_as_a_cron_actor_named_after_the_job(self) -> None:
    @with_cron_context("cron.accrual_postings")
    async def run(ctx: CronContext) -> Any:
      return get_actor()

    assert await run() == CommitActor(type="cron", label="cron.accrual_postings")

  @CRON_CONTEXT_AT_PIN
  @pytest.mark.asyncio
  async def test_keeps_the_scope_across_awaits_inside_the_job(self) -> None:
    @with_cron_context("cron.recurring_invoices")
    async def run(ctx: CronContext) -> Any:
      await asyncio.sleep(0.001)
      await asyncio.sleep(0)
      return get_actor()

    assert await run() == CommitActor(type="cron", label="cron.recurring_invoices")

  @CRON_CONTEXT_AT_PIN
  @pytest.mark.asyncio
  async def test_lets_a_path_inside_the_job_that_opens_its_own_scope_record_its_own_actor(self) -> None:
    @with_cron_context("cron.pending_operations_expire")
    async def run(ctx: CronContext) -> Any:
      async def inner_actor() -> Any:
        return get_actor()

      inner = await run_with_actor(CommitActor(type="user"), inner_actor)
      return {"inner": inner, "outer": get_actor()}

    assert await run() == {"inner": CommitActor(type="user"), "outer": CommitActor(type="cron", label="cron.pending_operations_expire")}

  @pytest.mark.asyncio
  async def test_leaves_no_scope_behind_after_the_run(self) -> None:
    @with_cron_context("cron.bank_sync")
    async def run(ctx: CronContext) -> None:
      return None

    await run()
    assert get_actor() is None

  @CRON_CONTEXT_AT_PIN
  @ACTOR_CONTEXT_AT_PIN
  def test_records_no_commit_method_for_a_cron_commit(self) -> None:
    from api.bookkeeping import actor_context

    default_commit_method = actor_context.default_commit_method
    cron_commit_actor = cron_context.cron_commit_actor
    assert default_commit_method(cron_commit_actor("cron.bank_sync")) is None
