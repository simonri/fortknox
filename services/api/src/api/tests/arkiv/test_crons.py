"""Ports of src/app/api/arkiv/{derive,lint}/cron/__tests__/route.test.ts over real agreements. There is no request, so no CRON_SECRET
case; a run that answered 500 raises."""

import time
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.arkiv import jobs, repository
from api.arkiv import service as arkiv
from api.arkiv.service import ObserveSummary
from api.common.cron_context import CronContext, generate_request_id
from api.common.db_error import DatabaseError
from api.documents.repository import Fetched
from api.settings import settings
from api.tests.arkiv.conftest import break_table, insert_agreement, insert_fact
from api.tests.documents.conftest import insert_doc, rows
from api.tests.fixtures.pg import Seeded, seed_company
from api.worker import _sqlalchemy as worker_db
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

WEEK_AGO, YESTERDAY = "2026-09-07T04:40:00Z", "2026-09-14T04:40:00Z"


@pytest.fixture
def ctx() -> CronContext:
  return CronContext(request_id=generate_request_id(), log=structlog.get_logger("test/arkiv-cron"), started_at=round(time.time() * 1000))


class Seams:
  """The parts of the pass the rest of the module owns (observe, derive-company, the lint, the graph): what each was asked, and what
  it answers per company (an exception is raised)."""

  def __init__(self) -> None:
    self.observed: list[tuple[str, list[str] | None]] = []
    self.summary: dict[str, ObserveSummary | Exception] = {}
    self.facts: list[str] = []
    self.fact_errors: set[str] = set()
    self.lint: dict[str, dict[str, Any]] = {}
    self.linted: list[list[str]] = []
    self.stale: list[str] = []
    self.rebuilt: list[tuple[list[str], int]] = []

  async def observe(self, session: AsyncSession, company_id: str, today: str, *, agreement_ids: list[str] | None = None) -> ObserveSummary:
    assert today == "2026-09-15"
    self.observed.append((company_id, agreement_ids))
    answer = self.summary.get(company_id, ObserveSummary(checked=2, matched=1, missed=0))
    # A failure in the database must not take the run's transaction, and with it the next company, along.
    await session.execute(text("SELECT 1/0" if isinstance(answer, Exception) else "SELECT 1"))
    assert isinstance(answer, ObserveSummary)
    return answer

  async def derive_facts(self, _session: AsyncSession, company_id: str, _today: str, account_name: Any) -> dict[str, int]:
    assert account_name("1930") and account_name("0000") is None
    self.facts.append(company_id)
    if company_id in self.fact_errors:
      raise RuntimeError("ledger fetch failed: timeout")
    return {"recorded": 3, "retired": 1}

  async def lint_companies(self, _session: AsyncSession, company_ids: list[str], today: str) -> dict[str, dict[str, Any]]:
    assert today == "2026-09-15"
    self.linted.append(list(company_ids))
    return self.lint

  async def mark_stale(self, _session: AsyncSession, company_id: str) -> None:
    self.stale.append(company_id)

  async def refresh(self, _session: AsyncSession, company_ids: list[str], limit: int, _today: str) -> dict[str, int]:
    self.rebuilt.append((list(company_ids), limit))
    return {"refreshed": 0, "failed": 0}


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> Seams:
  seams = Seams()
  monkeypatch.setattr(jobs, "today_iso_stockholm", lambda: "2026-09-15")
  monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", "")
  monkeypatch.setattr(arkiv, "observe_obligations", seams.observe)
  monkeypatch.setattr(arkiv, "needs_rederivation", lambda derived_at: derived_at.day == 7)
  monkeypatch.setattr(arkiv, "derive_company_facts", seams.derive_facts)
  monkeypatch.setattr(arkiv, "lint_companies", seams.lint_companies)
  monkeypatch.setattr(arkiv, "mark_company_graph_stale", seams.mark_stale)
  monkeypatch.setattr(arkiv, "refresh_stale_graphs", seams.refresh)
  return seams


@pytest.fixture
def job_sessions(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  """The actors open their own session through the worker's session maker, here on the test's connection: what they leave
  uncommitted when they raise is rolled back."""

  def job_session() -> AsyncSession:
    return AsyncSession(bind=session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint")

  monkeypatch.setattr(worker_db, "_sqlalchemy_async_sessionmaker", job_session)


async def snapshot(session: AsyncSession, company: Seeded) -> None:
  await session.execute(text("INSERT INTO arkiv_graph_snapshots (company_id, graph) VALUES (:c, '{}')"), {"c": company.company_id})


async def stale_graphs(session: AsyncSession) -> set[UUID]:
  return {row["company_id"] for row in await rows(session, "SELECT company_id FROM arkiv_graph_snapshots WHERE stale")}


def enroll(monkeypatch: pytest.MonkeyPatch, *companies: Any) -> None:
  monkeypatch.setattr(settings, "ARKIV_BRAIN_COMPANY_IDS", ",".join(str(getattr(c, "company_id", c)) for c in companies))


async def derived(session: AsyncSession, company: Seeded, derived_at: str = YESTERDAY) -> UUID:
  """An agreement read from a document; answers the document."""
  document = await insert_doc(session, company)
  await insert_agreement(session, company, document, derived_at=derived_at)
  return document


def errors_of(logs: list[Any]) -> list[dict[str, Any]]:
  return [{k: v for k, v in log.items() if k != "log_level"} for log in logs if log["log_level"] == "error"]


class TestDerive:
  async def test_observes_every_company_in_the_rollout_and_requeues_agreements_older_than_a_week(
    self, session: AsyncSession, ctx: CronContext, seams: Seams, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company, outside = await seed_company(session), await seed_company(session)
    old = await derived(session, company, WEEK_AGO)
    await derived(session, company)
    await derived(session, outside, WEEK_AGO)
    enroll(monkeypatch, company)
    with capture_logs() as logs:
      out = await jobs.run_derive(session, ctx)
    facts = {"companies": 1, "recorded": 3, "retired": 1, "failed": 0}
    assert out == {"ok": True, "companies": 1, "checked": 2, "matched": 1, "missed": 0, "rederived": 1, "failed": 0, "facts": facts}
    assert seams.observed == [(str(company.company_id), None)]
    queued = await rows(session, "SELECT company_id, document_id, kind FROM document_jobs WHERE kind = 'derive'")
    assert queued == [{"company_id": company.company_id, "document_id": old, "kind": "derive"}]
    assert errors_of(logs) == []

  async def test_reads_every_agreement_so_a_rollout_company_past_the_thousandth_is_observed(
    self, session: AsyncSession, ctx: CronContext, seams: Seams, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    outside, company = await seed_company(session), await seed_company(session)
    documents = [{"id": uuid4(), "c": outside.company_id, "u": outside.user_id, "sha": f"{n:064x}"} for n in range(1000)]
    await session.execute(
      text("""
        INSERT INTO document_attachments (id, company_id, user_id, storage_path, file_name, mime_type, file_size_bytes, sha256_hash)
        VALUES (:id, :c, :u, :sha, 'avtal.pdf', 'application/pdf', 1, :sha)
      """),
      documents,
    )
    await session.execute(
      text("INSERT INTO agreements (company_id, kind, title, source_document_id, derived_at) VALUES (:c, 'rental', 'Avtal', :id, '2026-09-01T00:00:00Z')"),
      documents,
    )
    await derived(session, company)
    enroll(monkeypatch, company)
    assert (await jobs.run_derive(session, ctx))["companies"] == 1
    assert seams.observed == [(str(company.company_id), None)]

  async def test_keeps_going_when_one_company_fails_and_reports_it_as_one_error(
    self, session: AsyncSession, ctx: CronContext, seams: Seams, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    companies = [await seed_company(session) for _ in range(3)]
    for n, company in enumerate(companies):
      await derived(session, company, f"2026-09-1{n}T00:00:00Z")
    enroll(monkeypatch, *companies)
    first, last = str(companies[0].company_id), str(companies[2].company_id)
    seams.summary[first] = RuntimeError("transactions fetch failed: timeout")
    seams.fact_errors.add(last)
    with capture_logs() as logs:
      out = await jobs.run_derive(session, ctx)
    assert {k: out[k] for k in ("ok", "companies", "checked", "matched", "failed")} == {"ok": True, "companies": 3, "checked": 4, "matched": 2, "failed": 1}
    assert out["facts"] == {"companies": 3, "recorded": 6, "retired": 2, "failed": 1}
    assert len(seams.observed) == 3
    assert errors_of(logs) == [
      {"event": "arkiv derive failed for some companies", "observeFailed": 1, "factsFailed": 1, "manualFailed": 0, "companies": [first, last]}
    ]

  async def test_raises_when_every_company_failed(self, session: AsyncSession, ctx: CronContext, seams: Seams, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await seed_company(session)
    await derived(session, company)
    enroll(monkeypatch, company)
    seams.summary[str(company.company_id)] = RuntimeError("boom")
    with pytest.raises(RuntimeError, match="failed for all 1 companies"):
      await jobs.run_derive(session, ctx)

  @pytest.mark.usefixtures("job_sessions")
  @pytest.mark.parametrize("open_to_everyone", [False, True])
  async def test_a_run_whose_observed_companies_all_failed_keeps_what_it_wrote(
    self, session: AsyncSession, seams: Seams, monkeypatch: pytest.MonkeyPatch, open_to_everyone: bool
  ) -> None:
    """With `*` in the rollout no facts are derived, so the manual companies are the last step."""
    failing, other = await seed_company(session), await seed_company(session)
    old = await derived(session, failing, WEEK_AGO)
    terms = {"starts_on": "2026-01-01", "amount": 12500, "period": "monthly", "notice_months": 3}
    manual = await insert_agreement(session, other, None, origin="manual", ends_on="2027-12-31", **terms)
    enroll(monkeypatch, *(["*"] if open_to_everyone else [failing, other]))
    monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", str(other.company_id))
    seams.summary[str(failing.company_id)] = RuntimeError("boom")

    async def derive_facts(job: AsyncSession, company_id: str, _today: str, _account_name: Any) -> dict[str, int]:
      if company_id == str(other.company_id):
        await insert_fact(job, other, "legal_name", "Testbolaget AB")
      return {"recorded": 1, "retired": 0}

    async def observe(job: AsyncSession, company_id: str, today: str, *, agreement_ids: list[str] | None = None) -> ObserveSummary:
      summary = await seams.observe(job, company_id, today, agreement_ids=agreement_ids)
      await job.execute(text("UPDATE agreement_obligations SET status = 'missed' WHERE agreement_id = :a"), {"a": manual})
      return summary

    monkeypatch.setattr(arkiv, "derive_company_facts", derive_facts)
    monkeypatch.setattr(arkiv, "observe_obligations", observe)
    with pytest.raises(RuntimeError, match="arkiv derive failed for all 1 companies"):
      await jobs._run("arkiv.derive", jobs.run_derive)
    assert await rows(session, "SELECT document_id FROM document_jobs WHERE kind = 'derive'") == [{"document_id": old}]
    obligations = await rows(session, "SELECT DISTINCT agreement_id, status FROM agreement_obligations")
    assert obligations == [{"agreement_id": manual, "status": "missed"}]
    assert await rows(session, "SELECT DISTINCT company_id FROM deadlines WHERE source_key LIKE 'agreement:%'") == [{"company_id": other.company_id}]
    facts = await rows(session, "SELECT company_id, value_text FROM company_facts")
    assert facts == ([] if open_to_everyone else [{"company_id": other.company_id, "value_text": "Testbolaget AB"}])

  @pytest.mark.usefixtures("job_sessions")
  @pytest.mark.parametrize("queued_before", [0, 1])
  async def test_an_enqueue_that_raises_keeps_the_observations_and_the_jobs_before_it(
    self, session: AsyncSession, seams: Seams, monkeypatch: pytest.MonkeyPatch, queued_before: int
  ) -> None:
    company = await seed_company(session)
    for _ in range(2):
      await derived(session, company, WEEK_AGO)
    await snapshot(session, company)
    enroll(monkeypatch, company)

    async def observe(job: AsyncSession, company_id: str, _today: str) -> ObserveSummary:
      await repository.mark_graph_stale(job, company_id)
      return ObserveSummary(checked=1, matched=0, missed=0)

    enqueue: Callable[..., Any] = jobs.enqueue_document_job
    queued: list[Any] = []

    async def enqueue_until_it_fails(job: AsyncSession, company_id: Any, document_id: Any, kind: Any) -> bool:
      if len(queued) == queued_before:
        raise RuntimeError("enqueue derive failed: timeout")
      queued.append(document_id)
      return await enqueue(job, company_id, document_id, kind)

    monkeypatch.setattr(arkiv, "observe_obligations", observe)
    monkeypatch.setattr(jobs, "enqueue_document_job", enqueue_until_it_fails)
    with pytest.raises(RuntimeError, match="enqueue derive failed"):
      await jobs._run("arkiv.derive", jobs.run_derive)
    assert await stale_graphs(session) == {company.company_id}
    assert len(await rows(session, "SELECT id FROM document_jobs WHERE kind = 'derive'")) == queued_before

  async def test_raises_when_the_agreements_cannot_be_read(self, session: AsyncSession, ctx: CronContext, seams: Seams) -> None:
    await break_table(session, "agreements")
    with pytest.raises(DatabaseError, match="agreements"):
      await jobs.run_derive(session, ctx)

  async def test_leaves_the_manual_agreements_alone_while_the_bolaget_rollout_names_nobody(
    self, session: AsyncSession, ctx: CronContext, seams: Seams, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_agreement(session, await seed_company(session), None, origin="manual")
    monkeypatch.delattr(jobs, "refresh_manual_agreements")
    assert "manual" not in await jobs.run_derive(session, ctx)
    assert seams.observed == []

  async def test_refreshes_the_manual_agreements_of_rollout_companies_and_observes_them_unless_the_brain_pass_did(
    self, session: AsyncSession, ctx: CronContext, seams: Seams, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    brain, plain, outside = [await seed_company(session) for _ in range(3)]
    await derived(session, brain)
    manual = {c.company_id: [await insert_agreement(session, c, None, origin="manual")] for c in (brain, plain, outside)}
    manual[plain.company_id].append(await insert_agreement(session, plain, None, origin="manual"))
    await insert_agreement(session, plain, None, origin="manual", status="ended")
    enroll(monkeypatch, brain)
    monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", f"{brain.company_id},{plain.company_id}")
    refreshed = []

    async def refresh(_session: AsyncSession, company_id: UUID, today: str) -> Any:
      refreshed.append((company_id, today))
      return type("Refreshed", (), {"agreement_ids": [str(i) for i in manual[company_id]], "refreshed": 1})

    monkeypatch.setattr(jobs, "refresh_manual_agreements", refresh)
    out = await jobs.run_derive(session, ctx)
    assert out["manual"] == {"companies": 2, "refreshed": 2, "checked": 2, "matched": 1, "missed": 0, "failed": 0}
    assert sorted(refreshed, key=str) == sorted([(brain.company_id, "2026-09-15"), (plain.company_id, "2026-09-15")], key=str)
    # The first was observed whole by the brain pass; the second only for its manual agreements.
    assert seams.observed == [(str(brain.company_id), None), (str(plain.company_id), [str(i) for i in manual[plain.company_id]])]

  async def test_keeps_the_brain_result_when_the_manual_agreements_cannot_be_read(
    self, session: AsyncSession, ctx: CronContext, seams: Seams, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company = await seed_company(session)
    await derived(session, company, WEEK_AGO)
    enroll(monkeypatch, company)
    monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", "*")

    async def fails(_session: AsyncSession) -> Fetched:
      return Fetched(rows=[], error={"code": "42703", "message": "column agreements.origin does not exist"})

    monkeypatch.setattr(repository, "active_manual_agreement_companies", fails)
    out = await jobs.run_derive(session, ctx)
    assert (out["ok"], out["companies"], out["rederived"], out["manual"]["companies"], out["manual"]["refreshed"]) == (True, 1, 1, 0, 0)


class TestLint:
  async def test_lints_every_company_in_the_rollout_and_sums_what_it_filed(
    self, session: AsyncSession, ctx: CronContext, seams: Seams, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    enroll(monkeypatch, "co-1", "co-2")
    seams.lint = {"co-1": {"findings": 3, "opened": 1, "closed": 2, "autonomy": 1}, "co-2": {"error": "facts fetch failed: timeout"}}
    with capture_logs() as logs:
      out = await jobs.run_lint(session, ctx)
    graphs = {"refreshed": 0, "failed": 0}
    assert out == {"ok": True, "companies": 2, "findings": 3, "opened": 1, "closed": 2, "failed": 1, "graphs": graphs}
    assert seams.linted == [["co-1", "co-2"]]
    assert (seams.stale, seams.rebuilt) == (["co-1", "co-2"], [(["co-1", "co-2"], 100)])
    # A failed company is an error somebody sees, once per run.
    assert errors_of(logs) == [
      {"event": "arkiv lint failed for some companies", "failed": 1, "companies": ["co-2"], "firstReason": "facts fetch failed: timeout"}
    ]

  async def test_lints_every_company_when_the_rollout_is_everyone(
    self, session: AsyncSession, ctx: CronContext, seams: Seams, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company = await seed_company(session)
    monkeypatch.setattr(settings, "ARKIV_BRAIN_COMPANY_IDS", "*")
    await jobs.run_lint(session, ctx)
    assert str(company.company_id) in seams.linted[0]

  async def test_logs_no_error_on_a_clean_night(self, session: AsyncSession, ctx: CronContext, seams: Seams, monkeypatch: pytest.MonkeyPatch) -> None:
    enroll(monkeypatch, "co-1")
    seams.lint = {"co-1": {"findings": 1, "opened": 1, "closed": 0, "autonomy": 1}}
    with capture_logs() as logs:
      assert (await jobs.run_lint(session, ctx))["ok"]
    assert errors_of(logs) == []

  async def test_raises_when_every_company_failed(self, session: AsyncSession, ctx: CronContext, seams: Seams, monkeypatch: pytest.MonkeyPatch) -> None:
    enroll(monkeypatch, "co-1", "co-2")
    seams.lint = {"co-1": {"error": "facts fetch failed: timeout"}, "co-2": {"error": "facts fetch failed: timeout"}}
    with pytest.raises(RuntimeError, match="failed for all 2 companies"):
      await jobs.run_lint(session, ctx)

  @pytest.mark.usefixtures("job_sessions")
  @pytest.mark.parametrize("rebuild_error", [None, "graph snapshot list failed: timeout"])
  async def test_a_run_that_raises_keeps_what_it_wrote(
    self, session: AsyncSession, seams: Seams, monkeypatch: pytest.MonkeyPatch, rebuild_error: str | None
  ) -> None:
    """Both ways a run raises: every company's lint failed, and the rebuilds could not start."""
    first, second = await seed_company(session), await seed_company(session)
    await snapshot(session, first)
    await snapshot(session, second)
    enroll(monkeypatch, first, second)

    async def lint(job: AsyncSession, company_ids: list[str], _today: str) -> dict[str, dict[str, Any]]:
      await insert_fact(job, first, "legal_name", "Testbolaget AB")
      return {company_id: {"error": "facts fetch failed: timeout"} for company_id in company_ids}

    async def refresh(job: AsyncSession, _company_ids: list[str], _limit: int, _today: str) -> dict[str, int]:
      if rebuild_error:
        raise RuntimeError(rebuild_error)
      await job.execute(text("UPDATE arkiv_graph_snapshots SET stale = false, node_count = 7 WHERE company_id = :c"), {"c": first.company_id})
      return {"refreshed": 1, "failed": 1}

    monkeypatch.setattr(arkiv, "lint_companies", lint)
    monkeypatch.setattr(arkiv, "mark_company_graph_stale", repository.mark_graph_stale)
    monkeypatch.setattr(arkiv, "refresh_stale_graphs", refresh)
    with pytest.raises(RuntimeError, match=rebuild_error or "arkiv lint failed for all 2 companies"):
      await jobs._run("arkiv.lint", jobs.run_lint)
    assert len(await rows(session, "SELECT id FROM company_facts")) == 1
    assert await stale_graphs(session) == ({first.company_id, second.company_id} if rebuild_error else {second.company_id})
    assert len(await rows(session, "SELECT company_id FROM arkiv_graph_snapshots WHERE node_count = 7")) == (0 if rebuild_error else 1)

  async def test_does_nothing_when_no_company_is_in_the_rollout(self, session: AsyncSession, ctx: CronContext, seams: Seams) -> None:
    out = await jobs.run_lint(session, ctx)
    assert (out["ok"], out["companies"], seams.stale) == (True, 0, [])
