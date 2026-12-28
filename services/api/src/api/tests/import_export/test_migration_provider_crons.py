"""Ports of the arcim-migration cron route tests, now actors (api.migration_providers.jobs):

- cleanup/cron/__tests__/route.test.ts (7): the CRON_SECRET cases (2) have no counterpart (PLAN 4.5).
- complete-invoice-lines/cron/__tests__/route.test.ts (6): 1 CRON_SECRET case dropped.
- worker/cron/__tests__/route.test.ts (3): 1 CRON_SECRET case dropped.

The cleanup runs against real provider_otc and provider_consent_tokens rows; a 500 is the run raising, which the cron
context records as a failed run. The migration workers themselves are faked, as in the TS.
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.integrations.registry import extension_registry
from api.migration_providers import complete_bokio_supplier_invoices, consent_tokens, invoice_completion_worker, jobs, service
from api.migration_providers.consent_tokens import LegacySeal, open_consent_token
from api.models.user import User
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def cron_session(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  class SessionContext:
    async def __aenter__(self) -> AsyncSession:
      return session

    async def __aexit__(self, *_: Any) -> None:
      return None

  monkeypatch.setattr(jobs, "AsyncSessionMaker", SessionContext)
  monkeypatch.setattr(session, "commit", session.flush)
  monkeypatch.setenv("PERSONNUMMER_ENCRYPTION_KEY", "test-provider-token-key")


@pytest.fixture
def enabled(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(extension_registry, "get", lambda ext_id: {"id": ext_id})


async def consent(session: AsyncSession, company: UUID) -> UUID:
  return (
    await session.execute(text("INSERT INTO provider_consents (company_id, name, provider) VALUES (:c, 'Fortnox', 'fortnox') RETURNING id"), {"c": company})
  ).scalar_one()


async def otc(session: AsyncSession, consent_id: UUID, expires_in: timedelta) -> str:
  code = uuid4().hex
  await session.execute(
    text("INSERT INTO provider_otc (code, consent_id, expires_at) VALUES (:code, :c, :at)"),
    {"code": code, "c": consent_id, "at": datetime.now(UTC) + expires_in},
  )
  return code


async def codes(session: AsyncSession) -> set[str]:
  return set((await session.execute(text("SELECT code FROM provider_otc"))).scalars())


async def tokens(session: AsyncSession, consent_id: UUID, access: str, refresh: str | None) -> None:
  await session.execute(
    text("INSERT INTO provider_consent_tokens (consent_id, provider, access_token, refresh_token) VALUES (:c, 'fortnox', :a, :r)"),
    {"c": consent_id, "a": access, "r": refresh},
  )


class TestCleanup:
  async def test_deletes_only_rows_that_have_reached_expiry_and_reports_the_count(self, session: AsyncSession, user: User) -> None:
    consent_id = await consent(session, await make_company(session, user))
    for expired in (timedelta(0), timedelta(minutes=-1), timedelta(days=-2)):
      await otc(session, consent_id, expired)
    alive = await otc(session, consent_id, timedelta(minutes=5))

    assert await jobs.run_oauth_cleanup() == {"data": {"deleted": 3, "legacyTokensSealed": 0}}
    assert await codes(session) == {alive}

  async def test_succeeds_when_no_rows_have_expired(self) -> None:
    assert await jobs.run_oauth_cleanup() == {"data": {"deleted": 0, "legacyTokensSealed": 0}}

  async def test_a_database_failure_fails_the_run(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    real = jobs.text
    monkeypatch.setattr(jobs, "text", lambda sql: real(sql.replace("provider_otc", "no_such_provider_otc")))
    with pytest.raises(Exception, match="no_such_provider_otc"):
      await jobs.run_oauth_cleanup()

  async def test_seals_the_legacy_provider_tokens_and_reports_the_count(self, session: AsyncSession, user: User) -> None:
    company = await make_company(session, user)
    legacy, half, sealed = [await consent(session, company) for _ in range(3)]
    await tokens(session, legacy, "plain-access", "plain-refresh")
    await tokens(session, half, consent_tokens.seal_consent_token("a2"), "plain-refresh-2")
    kept = consent_tokens.seal_consent_token("a3")
    await tokens(session, sealed, kept, None)

    assert await jobs.run_oauth_cleanup() == {"data": {"deleted": 0, "legacyTokensSealed": 2}}
    rows = {
      r.consent_id: (r.access_token, r.refresh_token)
      for r in (await session.execute(text("SELECT consent_id, access_token, refresh_token FROM provider_consent_tokens"))).all()
    }
    assert all(value.startswith("pct1:") for pair in rows.values() for value in pair if value)
    assert [open_consent_token(v) for v in rows[legacy]] == ["plain-access", "plain-refresh"]
    assert [open_consent_token(v) for v in rows[half]] == ["a2", "plain-refresh-2"]
    assert rows[sealed] == (kept, None)
    assert await jobs.run_oauth_cleanup() == {"data": {"deleted": 0, "legacyTokensSealed": 0}}

  async def test_a_failed_token_read_fails_the_run_after_the_expired_states_are_gone(
    self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await otc(session, await consent(session, await make_company(session, user)), timedelta(minutes=-1))

    async def fails(_session: AsyncSession) -> LegacySeal:
      raise RuntimeError("private database detail")

    monkeypatch.setattr(jobs, "seal_legacy_consent_tokens", fails)
    with pytest.raises(RuntimeError, match="private database detail"):
      await jobs.run_oauth_cleanup()
    assert await codes(session) == set()


class Completion:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.deadlines: list[int] = []
    self.summary: dict[str, Any] | Exception = {"completed": 0}
    self.supplier: list[dict[str, Any]] | Exception = []
    monkeypatch.setattr(invoice_completion_worker, "run_invoice_completion", self.run_customer)
    monkeypatch.setattr(complete_bokio_supplier_invoices, "run_bokio_supplier_completion", self.run_supplier)

  async def run_customer(self, _session: AsyncSession, deadline: int) -> dict[str, Any]:
    self.deadlines.append(deadline)
    if isinstance(self.summary, Exception):
      raise self.summary
    return self.summary

  async def run_supplier(self, _session: AsyncSession, _deadline: int) -> list[dict[str, Any]]:
    if isinstance(self.supplier, Exception):
      raise self.supplier
    return self.supplier


@pytest.fixture
def completion(monkeypatch: pytest.MonkeyPatch, enabled: None) -> Completion:
  return Completion(monkeypatch)


class TestInvoiceCompletion:
  async def test_is_skipped_for_a_disabled_extension(self, completion: Completion, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(extension_registry, "get", lambda _ext_id: None)
    assert await jobs.run_complete_invoice_lines() == {"skipped": True, "reason": "extension_disabled", "processed": 0}
    assert completion.deadlines == []

  async def test_starts_the_absolute_deadline_before_initialization_and_returns_partial_counts_unchanged(
    self, completion: Completion, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    import api.common.cron_context as cron_context

    clock = {"now": 1_790_000_000_000}
    monkeypatch.setattr(cron_context, "_now_ms", lambda: clock["now"])

    def gate(ext_id: str) -> dict[str, str]:
      clock["now"] += 30_000
      return {"id": ext_id}

    monkeypatch.setattr(extension_registry, "get", gate)
    completion.summary = {"completed": 4, "deferred": 2, "uncertain": 1, "budgetReachedAt": "provider-listing", "backlogComplete": None}
    result = await jobs.run_complete_invoice_lines()
    assert completion.deadlines == [1_790_000_000_000 + 240_000]
    assert result == {"data": completion.summary, "supplierCompletion": []}

  async def test_continues_customer_completion_when_the_supplier_queue_fails_and_reports_the_code(self, completion: Completion) -> None:
    failure = RuntimeError("BOKIO_COMPLETION_QUEUE_READ_FAILED")
    failure.code = "42501"  # type: ignore[attr-defined]
    completion.supplier = failure
    with capture_logs() as logs:
      result = await jobs.run_complete_invoice_lines()
    assert result["supplierCompletion"] == {"failed": True}
    assert len(completion.deadlines) == 1
    [error] = [entry for entry in logs if entry["log_level"] == "error"]
    assert (error["event"], error["code"], error["exc_info"]) == ("Bokio supplier completion failed", "42501", failure)

  async def test_takes_a_supplier_pass_that_ran_out_of_time_as_a_deferral(self, completion: Completion) -> None:
    completion.supplier = RuntimeError("MIGRATION_DEADLINE")
    with capture_logs() as logs:
      await jobs.run_complete_invoice_lines()
    assert [entry for entry in logs if entry["log_level"] == "error"] == []
    assert "Bokio supplier completion deferred: out of time" in [entry["event"] for entry in logs if entry["log_level"] == "warning"]

  async def test_surfaces_a_discovery_failure_instead_of_an_empty_successful_run(self, completion: Completion) -> None:
    completion.summary = RuntimeError("database unavailable")
    with pytest.raises(RuntimeError, match="database unavailable"):
      await jobs.run_complete_invoice_lines()


class TestMigrationWorker:
  async def test_does_not_run_a_disabled_extension(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(extension_registry, "get", lambda _ext_id: None)
    assert await jobs.run_migration_worker() == {"skipped": True, "reason": "extension_disabled", "processed": 0}

  async def test_runs_without_a_browser_or_user_session_and_reports_its_checkpoints(self, enabled: None, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[None] = []

    async def worker() -> dict[str, Any]:
      calls.append(None)
      return {"jobs": 1, "batches": 20}

    monkeypatch.setattr(service, "run_provider_migration_worker", worker)
    assert await jobs.run_migration_worker() == {"data": {"jobs": 1, "batches": 20}}
    assert len(calls) == 1
