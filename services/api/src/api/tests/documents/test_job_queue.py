"""Port of src/lib/documents/jobs/__tests__/queue.test.ts (36).

The TS cases scripted the claim and the writes on a Supabase double. Here the jobs are document_jobs rows claimed by
the ported claim functions, the next steps are queued by the real enqueue_document_job, and every settle is read back
from the row. The steps' own work (the read by plan, the classifier, the extraction, arkiv's derivation and facts) is
stood in for, as the TS mocked those modules.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from api.arkiv import service as arkiv
from api.documents import job_queue, repository
from api.documents import service as documents_service
from api.documents.classify.classify import ClassifyOutcome, CompanyIdentity
from api.documents.read import store
from api.documents.read.lanes import ReadPlan
from api.tests.documents.conftest import ArkivFake, fake_while_stubbed, insert_doc, row, rows, seed
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@dataclass
class Steps:
  """What each step calls, stood in for; `enqueued` records every enqueue_document_job (the real one still runs)."""

  plans: list[tuple[ReadPlan | None, dict[str, Any] | None]] = field(default_factory=list)
  classified: Any = None
  extracted: Any = None
  derived: Any = None
  facts: Any = None
  extract_calls: list[str] = field(default_factory=list)
  derive_calls: list[str] = field(default_factory=list)
  facts_calls: list[str] = field(default_factory=list)
  enqueued: list[tuple[str, str, str]] = field(default_factory=list)
  classify: Any = None


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch, arkiv_fake: ArkivFake) -> Steps:
  s = Steps()
  enqueue = documents_service.enqueue_document_job

  async def read_document_by_plan(_session: Any, _doc: dict[str, Any], now: Any = None) -> Any:
    return s.plans.pop(0)

  async def classify_document(session: Any, document_id: str, identity: CompanyIdentity) -> Any:
    return await s.classify(session, document_id, identity) if s.classify is not None else s.classified

  async def load_company_identity(_session: Any, _company_id: Any) -> CompanyIdentity:
    return CompanyIdentity(name="Exempelbolaget AB", org_number=None)

  async def extract_document(_session: Any, document_id: str, _identity: CompanyIdentity) -> Any:
    s.extract_calls.append(str(document_id))
    return s.extracted

  async def derive_document(_session: Any, document_id: str) -> Any:
    s.derive_calls.append(document_id)
    return s.derived

  async def record_facts_for_document(_session: Any, document_id: str) -> Any:
    s.facts_calls.append(document_id)
    return s.facts

  async def recorded_enqueue(session: Any, company_id: Any, document_id: Any, kind: Any) -> bool:
    s.enqueued.append((str(company_id), str(document_id), kind))
    queued = await enqueue(session, company_id, document_id, kind)
    # Queued for a later run: the run claims until nothing is due, and the TS claim handed out only the scripted jobs.
    await session.execute(
      text(
        "UPDATE document_jobs SET run_after = now() + interval '1 hour' WHERE document_id = CAST(CAST(:d AS text) AS uuid) AND kind = :k AND status = 'queued'"
      ),
      {"d": document_id, "k": kind},
    )
    return queued

  monkeypatch.setattr(store, "read_document_by_plan", read_document_by_plan)
  monkeypatch.setattr(job_queue, "classify_document", classify_document)
  monkeypatch.setattr(job_queue, "load_company_identity", load_company_identity)
  monkeypatch.setattr(job_queue, "extract_document", extract_document)
  monkeypatch.setattr(arkiv, "derive_document", derive_document)
  monkeypatch.setattr(arkiv, "record_facts_for_document", record_facts_for_document)
  monkeypatch.setattr(documents_service, "enqueue_document_job", recorded_enqueue)
  # derive.ts agreementKindFor and predicates.ts hasFactPredicates, the TS bodies, while they are arkiv's stubs.
  fake_while_stubbed(monkeypatch, arkiv, "agreement_kind_for", lambda t: t.removeprefix("agreement.") if t and t.startswith("agreement.") else None, "x")
  fake_while_stubbed(monkeypatch, arkiv, "has_fact_predicates", lambda t: bool(t) and t in arkiv.FIELD_PREDICATES, "x")
  return s


async def add_job(session: AsyncSession, seeded: Seeded, document_id: UUID, kind: str, *, attempts: int = 0, due_minutes_ago: int = 1) -> UUID:
  """A due job, as an upload or an earlier step queued it; `due_minutes_ago` orders the claim (oldest due first)."""
  return (
    await session.execute(
      text("""
        INSERT INTO document_jobs (company_id, document_id, kind, attempts, run_after)
        VALUES (:c, :d, :k, :a, now() - make_interval(mins => :m))
        RETURNING id
      """),
      {"c": seeded.company_id, "d": document_id, "k": kind, "a": attempts, "m": due_minutes_ago},
    )
  ).scalar_one()


async def job_row(session: AsyncSession, job_id: UUID) -> dict[str, Any]:
  found = await row(session, "SELECT status, result, last_error, attempts, run_after, locked_at, locked_by FROM document_jobs WHERE id = :id", id=job_id)
  assert found is not None
  return found


async def queued_kinds(session: AsyncSession, document_id: UUID) -> list[str]:
  found = await rows(session, "SELECT kind FROM document_jobs WHERE document_id = :d AND status = 'queued' ORDER BY kind", d=document_id)
  return [r["kind"] for r in found]


def run(session: AsyncSession, **over: Any) -> Any:
  return job_queue.run_document_jobs(session, **{"worker": "test", "deadline_at": float(2**53 - 1), **over})


def now_ms() -> float:
  """A clock near the database's own now(): a run claims again whatever its settles left due."""
  return float(int(datetime.now(UTC).timestamp()) * 1000)


@dataclass
class Logged:
  warn: list[tuple[str, Any]] = field(default_factory=list)
  error: list[tuple[str, Any]] = field(default_factory=list)


@pytest.fixture
def logged(monkeypatch: pytest.MonkeyPatch) -> Logged:
  calls = Logged()
  monkeypatch.setattr(
    job_queue,
    "log",
    SimpleNamespace(
      info=lambda *_a: None,
      warn=lambda message, fields=None: calls.warn.append((message, fields)),
      error=lambda message, fields=None: calls.error.append((message, fields)),
    ),
  )
  return calls


def counted(monkeypatch: pytest.MonkeyPatch, owner: Any, name: str) -> list[tuple[Any, ...]]:
  """The calls to `owner.name`, spied on around the real one."""
  calls: list[tuple[Any, ...]] = []
  real = getattr(owner, name)

  async def spy(*args: Any) -> Any:
    calls.append(args)
    return await real(*args)

  monkeypatch.setattr(owner, name, spy)
  return calls


OUTAGE = "provider_unavailable: 503 Bedrock is unable to process your request."
READER_OUTAGE = "reader_unavailable: 503 Bedrock is unable to process your request."
LIVE = ReadPlan(lane="live", allow_model=True, max_model_pages=None)


def steps_classify(steps: Steps, classify: Any) -> None:
  """The classifier as a function of its own, for a case whose answers change from call to call."""
  steps.classify = classify


def classified(doc_type: str, admission: str = "admitted") -> ClassifyOutcome:
  return ClassifyOutcome(status="classified", classification=SimpleNamespace(doc_type=doc_type), admission=admission)  # type: ignore[arg-type]


class TestEnqueueDocumentJob:
  async def test_queues_through_the_rpc_and_says_whether_a_job_was_queued(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded)
    assert await documents_service.enqueue_document_job(session, seeded.company_id, doc, "extract") is True
    assert await queued_kinds(session, doc) == ["extract"]
    assert await documents_service.enqueue_document_job(session, seeded.company_id, doc, "extract") is False

  async def test_throws_when_the_rpc_fails(self, session: AsyncSession, seeded: Seeded) -> None:
    with pytest.raises(RuntimeError, match="^enqueue read failed: "):
      await documents_service.enqueue_document_job(session, seeded.company_id, UUID(int=0), "read")


class TestEnqueueMissingExtractions:
  @pytest.fixture
  def calls(self, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    recorded: list[Any] = []
    real = repository.enqueue_missing_document_extractions

    async def missing(session: Any, company_ids: Any, limit: int) -> int:
      recorded.append((company_ids, limit))
      return await real(session, company_ids, limit)

    monkeypatch.setattr(repository, "enqueue_missing_document_extractions", missing)
    return recorded

  async def test_does_nothing_when_nobody_is_in_the_rollout(self, session: AsyncSession, seeded: Seeded, calls: list[Any], arkiv_fake: ArkivFake) -> None:
    arkiv_fake.rollout = []
    assert await job_queue.enqueue_missing_extractions(session, 20) == 0
    assert calls == []

  async def test_passes_the_listed_companies_or_null_for_everyone(self, session: AsyncSession, seeded: Seeded, calls: list[Any], arkiv_fake: ArkivFake) -> None:
    for _ in range(3):
      await insert_doc(session, seeded, doc_type="agreement.loan", admission_state="admitted", page_count=2)
    arkiv_fake.rollout = [str(seeded.company_id)]
    assert await job_queue.enqueue_missing_extractions(session, 20) == 3
    assert calls[-1] == ([str(seeded.company_id)], 20)
    arkiv_fake.rollout = "all"
    assert await job_queue.enqueue_missing_extractions(session, 20) == 0
    assert calls[-1] == (None, 20)


class TestRunDocumentJobs:
  @pytest.fixture(autouse=True)
  def brain(self, arkiv_fake: ArkivFake, seeded: Seeded) -> None:
    arkiv_fake.rollout = [str(seeded.company_id)]

  async def test_reads_a_document_queues_its_classification_and_records_the_outcome(
    self, session: AsyncSession, seeded: Seeded, steps: Steps, arkiv_fake: ArkivFake
  ) -> None:
    doc = await insert_doc(session, seeded)
    job = await add_job(session, seeded, doc, "read")
    steps.plans = [(ReadPlan(lane="live", allow_model=True, max_model_pages=None), {"status": "read", "pages": 3, "reader": "pdf_text"})]

    assert await run(session) == {"claimed": 1, "done": 1, "failed": 0}
    assert steps.enqueued == [(str(seeded.company_id), str(doc), "classify")]
    settled = await job_row(session, job)
    assert (settled["status"], settled["result"], settled["last_error"], settled["locked_at"], settled["locked_by"]) == (
      "done",
      "read 3 pages (pdf_text, live)",
      None,
      None,
      None,
    )
    # The meter for pages lives in the store; the runner counts nothing for a read.
    assert arkiv_fake.usage == []

  async def test_queues_the_extraction_after_the_second_read_pass_of_a_capped_acting_document_and_stops_when_the_lane_is_done(
    self, session: AsyncSession, seeded: Seeded, steps: Steps
  ) -> None:
    doc = await insert_doc(session, seeded, doc_type="agreement.loan", read_error="partial:budget", admission_state="admitted")
    job = await add_job(session, seeded, doc, "read")
    steps.plans = [(ReadPlan(lane="history_loose", allow_model=True, max_model_pages=None), {"status": "read", "pages": 6, "reader": "claude_vision"})]
    assert (await run(session))["done"] == 1
    assert (str(seeded.company_id), str(doc), "extract") in steps.enqueued
    assert (await job_row(session, job))["result"] == "read 6 pages (claude_vision, history_loose)"

    receipt = await insert_doc(session, seeded, doc_type="receipt", read_error="partial:budget", admission_state="admitted")
    second = await add_job(session, seeded, receipt, "read")
    steps.plans = [(None, None)]
    assert (await run(session))["done"] == 1
    assert ((await job_row(session, second))["status"], (await job_row(session, second))["result"]) == ("done", "skipped: lane_done")

  async def test_reads_and_classifies_for_every_company_but_extracts_only_in_the_brain_rollout(
    self, session: AsyncSession, seeded: Seeded, steps: Steps, arkiv_fake: ArkivFake
  ) -> None:
    arkiv_fake.rollout = ["someone-else"]
    doc = await insert_doc(session, seeded)
    read = await add_job(session, seeded, doc, "read", due_minutes_ago=2)
    extract = await add_job(session, seeded, doc, "extract")
    steps.plans = [(ReadPlan(lane="live", allow_model=True, max_model_pages=None), {"status": "read", "pages": 1, "reader": "pdf_text"})]

    assert (await run(session))["done"] == 2
    assert steps.enqueued == [(str(seeded.company_id), str(doc), "classify")]
    assert (await job_row(session, read))["status"] == "done"
    assert ((await job_row(session, extract))["status"], (await job_row(session, extract))["result"]) == ("done", "skipped: not_in_rollout")

  async def test_queues_extraction_for_an_admitted_document_and_fails_a_broken_extraction_with_backoff(
    self, session: AsyncSession, seeded: Seeded, steps: Steps, arkiv_fake: ArkivFake
  ) -> None:
    doc = await insert_doc(session, seeded)
    other = await insert_doc(session, seeded)
    await add_job(session, seeded, doc, "classify", due_minutes_ago=2)
    broken = await add_job(session, seeded, other, "extract", attempts=2)
    steps.classified = classified("agreement.loan")
    steps.extracted = {"status": "error", "reason": "model timeout"}
    t0 = datetime.fromtimestamp(now_ms() / 1000, UTC)

    assert await run(session, now=lambda: t0.timestamp() * 1000) == {"claimed": 2, "done": 1, "failed": 1}
    assert (str(seeded.company_id), str(doc), "extract") in steps.enqueued
    # A classified document counts once; a failed extraction counts nothing.
    assert arkiv_fake.usage == [(str(seeded.company_id), "documents", 1)]
    failed = await job_row(session, broken)
    assert (failed["status"], failed["last_error"], failed["run_after"], failed["locked_at"], failed["locked_by"]) == (
      "failed",
      "model timeout",
      t0 + timedelta(minutes=8),
      None,
      None,
    )

  async def test_settles_a_job_the_period_lock_trigger_refuses_as_skipped_instead_of_retrying_it_five_times(
    self, session: AsyncSession, seeded: Seeded, steps: Steps, arkiv_fake: ArkivFake
  ) -> None:
    doc = await insert_doc(session, seeded)
    job = await add_job(session, seeded, doc, "classify")
    steps.classified = ClassifyOutcome(status="error", reason="document update failed: Cannot attach documents to entries in a locked/closed fiscal period")
    assert await run(session) == {"claimed": 1, "done": 1, "failed": 0}
    settled = await job_row(session, job)
    assert (settled["status"], settled["result"]) == ("done", "skipped: period_locked")
    assert arkiv_fake.usage == []

  async def test_settles_a_step_the_trigger_itself_refuses_and_runs_the_next_job_in_the_same_transaction(
    self, session: AsyncSession, seeded: Seeded, steps: Steps, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """The port's case for the savepoint around a step: the database's own refusal rolls the step back, the settle
    lands and the batch goes on, as each PostgREST call failing alone did."""
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    locked = await insert_doc(session, seeded, journal_entry_id=entry)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p"), {"p": seeded.fiscal_period_id})
    refused = await add_job(session, seeded, locked, "classify", due_minutes_ago=2)
    later = await add_job(session, seeded, await insert_doc(session, seeded), "extract")

    async def classify_document(session: Any, document_id: str, _identity: Any) -> Any:
      await session.execute(text("UPDATE document_attachments SET doc_type = 'receipt' WHERE id = CAST(CAST(:d AS text) AS uuid)"), {"d": document_id})
      raise AssertionError("the trigger refuses the update")

    monkeypatch.setattr(job_queue, "classify_document", classify_document)
    steps.extracted = {"status": "skipped", "reason": "no_type"}
    assert await run(session) == {"claimed": 2, "done": 2, "failed": 0}
    settled = await job_row(session, refused)
    assert (settled["status"], settled["result"], settled["last_error"]) == (
      "done",
      "skipped: period_locked",
      "Cannot attach documents to entries in a locked/closed fiscal period",
    )
    assert ((await job_row(session, later))["status"], (await job_row(session, later))["result"]) == ("done", "skipped: no_type")

  async def test_reads_the_rest_of_a_capped_loose_history_document_before_extracting_it_when_it_is_an_acting_type(
    self, session: AsyncSession, seeded: Seeded, steps: Steps
  ) -> None:
    doc = await insert_doc(session, seeded, read_error="partial:budget")
    job = await add_job(session, seeded, doc, "classify")
    steps.classified = classified("agreement.loan")
    assert (await run(session))["done"] == 1
    assert steps.enqueued == [(str(seeded.company_id), str(doc), "read")]
    assert (await job_row(session, job))["result"] == "classified agreement.loan (admitted), reading the rest"

  async def test_keeps_retrying_while_no_model_is_configured_instead_of_finishing_the_job(self, session: AsyncSession, seeded: Seeded, steps: Steps) -> None:
    doc = await insert_doc(session, seeded)
    job = await add_job(session, seeded, doc, "extract")
    steps.extracted = {"status": "skipped", "reason": "ai_unconfigured"}
    assert (await run(session))["failed"] == 1
    settled = await job_row(session, job)
    assert (settled["status"], settled["last_error"]) == ("failed", "ai_unconfigured")

  async def test_settles_a_classification_that_did_not_match_the_schema_on_its_first_attempt_instead_of_asking_the_same_prompt_five_times(
    self, session: AsyncSession, seeded: Seeded, steps: Steps, arkiv_fake: ArkivFake, logged: Logged
  ) -> None:
    # Seen 2026-11-09: each such job spent five model calls and gave up with the document still untyped.
    reason = "classification did not match schema: confidence Too big: expected number to be <=1"
    doc = await insert_doc(session, seeded)
    job = await add_job(session, seeded, doc, "classify")
    asked: list[str] = []

    async def classify_document(_session: Any, document_id: str, _identity: Any) -> Any:
      asked.append(document_id)
      return ClassifyOutcome(status="error", reason=reason)

    steps_classify(steps, classify_document)
    assert await run(session) == {"claimed": 1, "done": 1, "failed": 0}
    assert asked == [str(doc)]
    # Done, so no claim takes it again; the backoff untouched, and the validation message kept for whoever looks.
    settled = await job_row(session, job)
    assert (settled["status"], settled["result"], settled["last_error"], settled["attempts"], settled["locked_at"], settled["locked_by"]) == (
      "done",
      "skipped: schema_mismatch",
      reason,
      1,
      None,
      None,
    )
    assert arkiv_fake.usage == []
    # Reported once, on the attempt that settles it, not as a retry warning.
    assert [m for m, _ in logged.error] == ["document classification did not match schema, left for a person"]
    fields = logged.error[0][1]
    assert (fields["job"], fields["doc"], fields["attempt"], fields["reason"]) == (str(job), str(doc), 1, reason)
    assert logged.warn == []

  async def test_keeps_retrying_any_other_classify_failure_with_backoff(self, session: AsyncSession, seeded: Seeded, steps: Steps) -> None:
    job = await add_job(session, seeded, await insert_doc(session, seeded), "classify")
    steps.classified = ClassifyOutcome(status="error", reason="insert failed: deadlock detected")
    assert (await run(session))["failed"] == 1
    settled = await job_row(session, job)
    assert (settled["status"], settled["last_error"]) == ("failed", "insert failed: deadlock detected")

  async def test_waits_out_a_provider_outage_with_a_long_backoff_instead_of_spending_the_attempts_in_half_an_hour(
    self, session: AsyncSession, seeded: Seeded, steps: Steps
  ) -> None:
    t0 = now_ms()
    steps.classified = ClassifyOutcome(status="error", reason=OUTAGE)
    for attempts, minutes in ((1, 30), (2, 60), (3, 120), (4, 240)):
      job = await add_job(session, seeded, await insert_doc(session, seeded), "classify", attempts=attempts - 1)
      assert (await run(session, now=lambda: t0))["failed"] == 1
      settled = await job_row(session, job)
      assert (settled["status"], settled["run_after"]) == ("failed", datetime.fromtimestamp((t0 + minutes * 60_000) / 1000, UTC))

  async def test_treats_a_missing_reader_like_a_provider_outage(self, session: AsyncSession, seeded: Seeded, steps: Steps) -> None:
    job = await add_job(session, seeded, await insert_doc(session, seeded), "read", attempts=1)
    steps.plans = [(LIVE, {"status": "error", "reason": READER_OUTAGE})]
    t0 = now_ms()
    assert (await run(session, now=lambda: t0))["failed"] == 1
    settled = await job_row(session, job)
    assert (settled["status"], settled["run_after"]) == ("failed", datetime.fromtimestamp((t0 + 60 * 60_000) / 1000, UTC))

  async def test_retries_a_step_the_runs_own_stop_cut_on_the_short_schedule_the_provider_is_not_down_the_step_did_not_fit(
    self, session: AsyncSession, seeded: Seeded, steps: Steps
  ) -> None:
    t0 = now_ms()
    cut = "reader_unavailable: Request timed out: the run's time was up 95 s into the model call"
    job = await add_job(session, seeded, await insert_doc(session, seeded), "read")
    steps.plans = [(LIVE, {"status": "error", "reason": cut})]
    assert (await run(session, now=lambda: t0))["failed"] == 1
    # Two minutes, not the outage's thirty: the next run gives it the whole run. The attempt stays spent.
    settled = await job_row(session, job)
    assert (settled["status"], settled["last_error"], settled["run_after"], settled["attempts"], settled["locked_at"], settled["locked_by"]) == (
      "failed",
      cut,
      datetime.fromtimestamp((t0 + 2 * 60_000) / 1000, UTC),
      1,
      None,
      None,
    )

    # The call's own limit running out is the provider not answering: the outage schedule, as before.
    other = await add_job(session, seeded, await insert_doc(session, seeded), "read")
    steps.plans = [(LIVE, {"status": "error", "reason": "reader_unavailable: Request timed out: no answer from the model within 120 s"})]
    await run(session, now=lambda: t0)
    settled = await job_row(session, other)
    assert (settled["status"], settled["run_after"]) == ("failed", datetime.fromtimestamp((t0 + 30 * 60_000) / 1000, UTC))

  async def test_ends_the_read_job_out_of_attempts_when_the_reader_gave_the_document_up_and_leaves_the_report_to_the_reader(
    self, session: AsyncSession, seeded: Seeded, steps: Steps, logged: Logged
  ) -> None:
    gave_up = "read_failed: gave up after 5 readings without an answer: Request timed out"
    job = await add_job(session, seeded, await insert_doc(session, seeded), "read", attempts=2)
    steps.plans = [(LIVE, {"status": "error", "reason": gave_up})]
    assert await run(session) == {"claimed": 1, "done": 0, "failed": 1}
    # Failed with no attempts left: no claim takes it again, and the upload surface shows the read as failed.
    settled = await job_row(session, job)
    assert (settled["status"], settled["attempts"], settled["last_error"], settled["locked_at"], settled["locked_by"]) == ("failed", 5, gave_up, None, None)
    assert logged.error == []

  async def test_reports_the_attempt_that_gives_up_as_an_error_and_a_retry_as_a_warning(
    self, session: AsyncSession, seeded: Seeded, steps: Steps, logged: Logged
  ) -> None:
    retried = await add_job(session, seeded, await insert_doc(session, seeded), "extract", attempts=3, due_minutes_ago=2)
    last = await add_job(session, seeded, await insert_doc(session, seeded), "extract", attempts=4)
    steps.extracted = {"status": "error", "reason": "model timeout"}
    assert (await run(session))["failed"] == 2
    assert [(m, f["job"], f["attempt"]) for m, f in logged.warn] == [("document job failed", str(retried), 4)]
    assert len(logged.error) == 1
    message, fields = logged.error[0]
    assert (message, fields["job"], fields["attempt"], fields["company"], fields["reason"]) == (
      "document job gave up",
      str(last),
      5,
      str(seeded.company_id),
      "model timeout",
    )

  async def test_claims_no_job_once_the_deadline_has_passed_the_rest_stays_queued_untouched_for_the_next_tick(
    self, session: AsyncSession, seeded: Seeded, steps: Steps, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Claimed up front, a killed run left the unstarted jobs running for ten minutes with an attempt spent.
    claims = counted(monkeypatch, repository, "claim_document_jobs")
    first = await add_job(session, seeded, await insert_doc(session, seeded), "extract", due_minutes_ago=2)
    second = await add_job(session, seeded, await insert_doc(session, seeded), "extract", attempts=2)
    steps.extracted = {"status": "extracted", "schemaType": "agreement.loan", "reviewFields": []}
    ticks = [0, 100]

    assert await run(session, deadline_at=10, now=lambda: ticks.pop(0) if ticks else 100) == {"claimed": 1, "done": 1, "failed": 0}
    assert len(steps.extract_calls) == 1
    assert len(claims) == 1
    settled = await job_row(session, first)
    assert (settled["status"], settled["result"], settled["last_error"], settled["locked_at"], settled["locked_by"]) == (
      "done",
      "extracted agreement.loan",
      None,
      None,
      None,
    )
    # The second job was never claimed: nothing to hand back, no attempt to give back.
    untouched = await job_row(session, second)
    assert (untouched["status"], untouched["attempts"], untouched["locked_at"], untouched["locked_by"]) == ("queued", 2, None, None)

  async def test_claims_until_no_job_is_due_while_time_is_left_no_count_ends_the_run(
    self, session: AsyncSession, seeded: Seeded, steps: Steps, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # A cap of 8 a run held every company's documents behind one import's 17 000 read jobs for about 35 hours (crm#2166).
    claims = counted(monkeypatch, repository, "claim_document_jobs")
    for i in range(12):
      await add_job(session, seeded, await insert_doc(session, seeded), "extract", due_minutes_ago=20 - i)
    steps.extracted = {"status": "extracted", "schemaType": "generic", "reviewFields": []}
    assert await run(session) == {"claimed": 12, "done": 12, "failed": 0}
    assert (await row(session, "SELECT count(*) AS n FROM document_jobs WHERE company_id = :c AND status <> 'done'", c=seeded.company_id)) == {"n": 0}
    # The thirteenth claim found nothing due and ended the run.
    assert len(claims) == 13

  async def test_stops_the_run_when_the_provider_fails_three_jobs_in_a_row_instead_of_spending_an_attempt_of_every_due_job(
    self, session: AsyncSession, seeded: Seeded, steps: Steps, logged: Logged
  ) -> None:
    for i in range(6):
      await add_job(session, seeded, await insert_doc(session, seeded), "classify", due_minutes_ago=10 - i)
    steps.classified = ClassifyOutcome(status="error", reason=OUTAGE)
    assert await run(session) == {"claimed": 3, "done": 0, "failed": 3}
    # The other three were never claimed: their attempts are whole for when the provider is back.
    untouched = await rows(session, "SELECT attempts FROM document_jobs WHERE company_id = :c AND status = 'queued'", c=seeded.company_id)
    assert [r["attempts"] for r in untouched] == [0, 0, 0]
    assert [(m, f["inARow"]) for m, f in logged.warn if m.startswith("document jobs stopped")] == [
      ("document jobs stopped: the reader or the model provider failed jobs in a row", 3)
    ]

  async def test_keeps_going_past_provider_failures_that_are_not_in_a_row_a_job_that_ran_resets_the_count(
    self, session: AsyncSession, seeded: Seeded, steps: Steps
  ) -> None:
    for i in range(6):
      await add_job(session, seeded, await insert_doc(session, seeded), "classify", due_minutes_ago=10 - i)
    outage = ClassifyOutcome(status="error", reason=OUTAGE)
    answers = [outage, outage, ClassifyOutcome(status="skipped", reason="already_typed")]

    async def classify_document(_session: Any, _document_id: str, _identity: Any) -> Any:
      return answers.pop(0) if answers else outage

    steps_classify(steps, classify_document)
    # Two failures, a job that ran, then three failures in a row: the sixth claim is the third in a row.
    assert await run(session) == {"claimed": 6, "done": 1, "failed": 5}
    assert (await row(session, "SELECT count(*) AS n FROM document_jobs WHERE company_id = :c AND status = 'queued'", c=seeded.company_id)) == {"n": 0}

  async def test_queues_a_derivation_after_extracting_an_agreement_and_runs_it(
    self, session: AsyncSession, seeded: Seeded, steps: Steps, arkiv_fake: ArkivFake
  ) -> None:
    doc = await insert_doc(session, seeded)
    other = await insert_doc(session, seeded)
    await add_job(session, seeded, doc, "extract", due_minutes_ago=2)
    derive = await add_job(session, seeded, other, "derive")
    steps.extracted = {"status": "extracted", "schemaType": "agreement.loan", "reviewFields": []}
    steps.derived = {"status": "derived", "agreementId": "agr-1", "obligations": 14, "deadlines": 2, "counterparty": "proven", "waitingOn": ["notice_months"]}
    steps.facts = {"status": "recorded", "facts": 9, "subjectKind": "agreement"}

    assert await run(session) == {"claimed": 2, "done": 2, "failed": 0}
    assert (str(seeded.company_id), str(doc), "derive") in steps.enqueued
    assert steps.derive_calls == [str(other)]
    assert steps.facts_calls == [str(other)]
    settled = await job_row(session, derive)
    assert (settled["status"], settled["result"]) == ("done", "derived 14 obligations, 2 deadlines, 9 facts, waiting on notice_months")
    assert (str(seeded.company_id), "extractions", 1) in arkiv_fake.usage

  async def test_queues_a_derivation_for_a_registration_too_and_records_facts_even_when_no_agreement_is_derived(
    self, session: AsyncSession, seeded: Seeded, steps: Steps
  ) -> None:
    doc = await insert_doc(session, seeded)
    other = await insert_doc(session, seeded)
    await add_job(session, seeded, doc, "extract", due_minutes_ago=2)
    derive = await add_job(session, seeded, other, "derive")
    steps.extracted = {"status": "extracted", "schemaType": "registration.bolagsverket", "reviewFields": []}
    steps.derived = {"status": "skipped", "reason": "not_agreement"}
    steps.facts = {"status": "recorded", "facts": 12, "subjectKind": "company"}
    assert (await run(session))["done"] == 2
    assert (str(seeded.company_id), str(doc), "derive") in steps.enqueued
    assert (await job_row(session, derive))["result"] == "skipped: not_agreement; 12 facts"

  async def test_does_not_queue_a_derivation_for_a_record_without_facts_or_an_agreement(self, session: AsyncSession, seeded: Seeded, steps: Steps) -> None:
    doc = await insert_doc(session, seeded)
    await add_job(session, seeded, doc, "extract")
    steps.extracted = {"status": "extracted", "schemaType": "generic", "reviewFields": []}
    assert (await run(session))["done"] == 1
    assert [e for e in steps.enqueued if e[2] == "derive"] == []

  async def test_throws_when_the_claim_fails(self, session: AsyncSession, seeded: Seeded, steps: Steps, monkeypatch: pytest.MonkeyPatch) -> None:
    async def claim(*_args: Any) -> Any:
      raise RuntimeError("boom")

    monkeypatch.setattr(repository, "claim_document_jobs", claim)
    with pytest.raises(RuntimeError, match=r"^claim failed: boom$"):
      await run(session)

  async def test_fails_jobs_abandoned_on_their_last_attempt_before_claiming_and_reports_them_as_an_error(
    self, session: AsyncSession, seeded: Seeded, steps: Steps, logged: Logged, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    other = await seed(session, name="Annat AB")
    order: list[str] = []
    sweep, claim = repository.fail_abandoned_document_jobs, repository.claim_document_jobs

    async def swept(*args: Any) -> Any:
      order.append("fail_abandoned_document_jobs")
      return await sweep(*args)

    async def claimed(*args: Any) -> Any:
      order.append("claim_document_jobs")
      return await claim(*args)

    monkeypatch.setattr(repository, "fail_abandoned_document_jobs", swept)
    monkeypatch.setattr(repository, "claim_document_jobs", claimed)
    dead: list[UUID] = []
    for owner in (seeded, other):
      job = await add_job(session, owner, await insert_doc(session, owner), "read", attempts=5)
      await session.execute(
        text("UPDATE document_jobs SET status = 'running', locked_at = now() - interval '11 minutes', locked_by = 'cron:dead' WHERE id = :id"), {"id": job}
      )
      dead.append(job)
    # A worker still inside its last attempt is left alone.
    alive = await add_job(session, seeded, await insert_doc(session, seeded), "read", attempts=5)
    await session.execute(
      text("UPDATE document_jobs SET status = 'running', locked_at = now() - interval '2 minutes', locked_by = 'cron:alive' WHERE id = :id"), {"id": alive}
    )

    assert await run(session) == {"claimed": 0, "done": 0, "failed": 0}
    assert order == ["fail_abandoned_document_jobs", "claim_document_jobs"]
    assert len(logged.error) == 1
    message, fields = logged.error[0]
    assert message == "document jobs abandoned on their last attempt"
    assert fields["count"] == 2
    assert sorted(fields["jobs"]) == sorted(str(j) for j in dead)
    assert sorted(fields["companies"]) == sorted([str(seeded.company_id), str(other.company_id)])
    for job in dead:
      settled = await job_row(session, job)
      assert (settled["status"], settled["last_error"], settled["locked_at"], settled["locked_by"]) == (
        "failed",
        "worker stopped during the last attempt",
        None,
        None,
      )
    assert (await job_row(session, alive))["status"] == "running"

  async def test_reports_nothing_when_no_job_was_abandoned(self, session: AsyncSession, seeded: Seeded, steps: Steps, logged: Logged) -> None:
    await run(session)
    assert logged.error == []

  async def test_still_claims_and_runs_jobs_when_the_sweep_fails(
    self, session: AsyncSession, seeded: Seeded, steps: Steps, logged: Logged, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def sweep(*_args: Any) -> Any:
      raise RuntimeError("function fail_abandoned_document_jobs does not exist")

    monkeypatch.setattr(repository, "fail_abandoned_document_jobs", sweep)
    await add_job(session, seeded, await insert_doc(session, seeded), "extract")
    steps.extracted = {"status": "extracted", "schemaType": "generic", "reviewFields": []}
    summary = await run(session)
    assert (summary["claimed"], summary["done"]) == (1, 1)
    assert logged.error == [("abandoned document job sweep failed", {"reason": "function fail_abandoned_document_jobs does not exist"})]


class TestRunDocumentJobsCommits:
  async def test_commits_the_claim_and_each_settle_as_they_happen(
    self, session: AsyncSession, seeded: Seeded, steps: Steps, monkeypatch: pytest.MonkeyPatch, arkiv_fake: ArkivFake
  ) -> None:
    """The port's case: in the TS the claim and every settle were their own committed calls, so a worker that died
    mid-batch left the attempts counted. The cron hands its commit in for the same durability."""
    arkiv_fake.rollout = [str(seeded.company_id)]
    order: list[str] = []
    claim, settle = repository.claim_document_jobs, job_queue._settle_job

    async def claimed(*args: Any) -> Any:
      order.append("claim")
      return await claim(*args)

    async def settled(*args: Any) -> None:
      order.append("settle")
      await settle(*args)

    async def extract_document(_session: Any, document_id: str, _identity: Any) -> Any:
      order.append("step")
      return {"status": "skipped", "reason": "no_type"}

    async def commit() -> None:
      order.append("commit")

    monkeypatch.setattr(repository, "claim_document_jobs", claimed)
    monkeypatch.setattr(job_queue, "_settle_job", settled)
    monkeypatch.setattr(job_queue, "extract_document", extract_document)
    await add_job(session, seeded, await insert_doc(session, seeded), "extract", due_minutes_ago=2)
    await add_job(session, seeded, await insert_doc(session, seeded), "extract")
    assert (await run(session, commit=commit))["done"] == 2
    # The sweep, then each claim and each settle; the third claim found nothing due.
    assert order == ["commit", "claim", "commit", "step", "settle", "commit", "claim", "commit", "step", "settle", "commit", "claim", "commit"]


class TestRunDocumentJobFor:
  async def test_runs_the_one_due_step_of_a_document_now_and_settles_it(self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    claims: list[tuple[str, str]] = []
    real = repository.claim_document_job_for

    async def claim(session: Any, document_id: str, worker: str) -> Any:
      claims.append((document_id, worker))
      return await real(session, document_id, worker)

    monkeypatch.setattr(repository, "claim_document_job_for", claim)
    doc = await insert_doc(session, seeded)
    assert await job_queue.run_document_job_for(session, str(doc), "pipeline:user-1") is None
    assert claims == [(str(doc), "pipeline:user-1")]


class TestRunDocumentJobForLeavesToTheWorker:
  CUT = "reader_unavailable: Request timed out: the run's time was up 48 s into the model call"

  @pytest.fixture
  def claims(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """claim_document_job_for, answering that nothing is due (the TS queued an empty claim)."""
    calls: list[tuple[str, str]] = []

    async def claim(_session: Any, document_id: str, worker: str) -> Any:
      calls.append((document_id, worker))
      return []

    monkeypatch.setattr(repository, "claim_document_job_for", claim)
    return calls

  async def step(self, session: AsyncSession, seeded: Seeded, *, status: str, attempts: int, last_error: str, run_after_ms: float) -> UUID:
    doc = await insert_doc(session, seeded)
    job = await add_job(session, seeded, doc, "read", attempts=attempts)
    await session.execute(
      text("UPDATE document_jobs SET status = :s, last_error = :e, run_after = :r WHERE id = :id"),
      {"s": status, "e": last_error, "r": datetime.fromtimestamp(run_after_ms / 1000, UTC), "id": job},
    )
    return doc

  async def test_leaves_a_step_that_ran_out_of_its_runs_time_to_the_worker_due_or_not_a_watchers_polls_would_spend_every_attempt_on_it(
    self, session: AsyncSession, seeded: Seeded, claims: list[tuple[str, str]]
  ) -> None:
    t0 = now_ms()
    # Its short wait over or not, the route's minute would cut it again: the worker has five.
    for run_after in (t0 - 60_000, t0 + 60_000):
      doc = await self.step(session, seeded, status="failed", attempts=2, last_error=self.CUT, run_after_ms=run_after)
      assert await job_queue.run_document_job_for(session, str(doc), "pipeline:user-1", lambda: t0) is None
    # The claim retries a failed step at once, backoff or not: it is never asked.
    assert claims == []

  async def test_leaves_a_step_that_failed_on_the_provider_to_the_worker_while_its_wait_is_still_ahead(
    self, session: AsyncSession, seeded: Seeded, claims: list[tuple[str, str]]
  ) -> None:
    t0 = now_ms()
    # A read the reader got no answer for, and a classification the model gave none: both wait out the outage.
    for last_error in (READER_OUTAGE, OUTAGE):
      doc = await self.step(session, seeded, status="failed", attempts=1, last_error=last_error, run_after_ms=t0 + 1)
      assert await job_queue.run_document_job_for(session, str(doc), "pipeline:user-1", lambda: t0) is None
    # claim_document_job_for takes a failed step at once, backoff or not: asking it would spend an attempt a poll.
    assert claims == []

  async def test_claims_a_step_that_failed_on_the_provider_once_its_wait_is_over_as_before(
    self, session: AsyncSession, seeded: Seeded, claims: list[tuple[str, str]]
  ) -> None:
    t0 = now_ms()
    doc = await self.step(session, seeded, status="failed", attempts=1, last_error=READER_OUTAGE, run_after_ms=t0)
    await job_queue.run_document_job_for(session, str(doc), "pipeline:user-1", lambda: t0)
    assert claims == [(str(doc), "pipeline:user-1")]

  async def test_still_retries_at_once_a_step_that_failed_for_another_reason_wait_or_not_for_the_person_waiting(
    self, session: AsyncSession, seeded: Seeded, claims: list[tuple[str, str]]
  ) -> None:
    t0 = now_ms()
    doc = await self.step(session, seeded, status="failed", attempts=2, last_error="insert failed: deadlock detected", run_after_ms=t0 + 4 * 60_000)
    await job_queue.run_document_job_for(session, str(doc), "pipeline:user-1", lambda: t0)
    assert claims == [(str(doc), "pipeline:user-1")]

  async def test_does_not_let_a_step_out_of_attempts_hold_the_document_its_other_steps_still_run_for_the_person_waiting(
    self, session: AsyncSession, seeded: Seeded, claims: list[tuple[str, str]]
  ) -> None:
    # Cut by its run on its last attempt: never claimed again, and only re-queueing would clear its last_error.
    doc = await self.step(session, seeded, status="failed", attempts=5, last_error=self.CUT, run_after_ms=now_ms())
    await job_queue.run_document_job_for(session, str(doc), "pipeline:user-1")
    assert claims == [(str(doc), "pipeline:user-1")]

  async def test_spends_one_attempt_a_wait_not_one_a_poll_while_a_person_watches_an_upload_through_a_provider_outage(
    self, session: AsyncSession, seeded: Seeded, steps: Steps, logged: Logged, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    claims = counted(monkeypatch, repository, "claim_document_job_for")
    reads: list[str] = []

    async def read_document_by_plan(_session: Any, doc: dict[str, Any], now: Any = None) -> Any:
      reads.append(str(doc["id"]))
      return LIVE, {"status": "error", "reason": READER_OUTAGE}

    monkeypatch.setattr(store, "read_document_by_plan", read_document_by_plan)
    doc = await insert_doc(session, seeded)
    job = await add_job(session, seeded, doc, "read", due_minutes_ago=0)

    # The upload screen asks every 1.5 s, for a minute at a time.
    async def watch(start: float) -> None:
      for poll in range(40):
        await job_queue.run_document_job_for(session, str(doc), "pipeline:user-1", lambda at=start + poll * 1500: at)

    t0 = now_ms()
    await watch(t0)
    # One reading, one attempt, then the outage's half hour: before, five polls spent all five and gave the job up.
    assert len(reads) == 1
    settled = await job_row(session, job)
    assert (settled["status"], settled["attempts"], settled["last_error"], settled["run_after"]) == (
      "failed",
      1,
      READER_OUTAGE,
      datetime.fromtimestamp((t0 + 30 * 60_000) / 1000, UTC),
    )

    # Once the wait is over, a poll asks again, as the worker would: one more attempt, and the next wait is an hour.
    t1 = t0 + 30 * 60_000
    await watch(t1)
    assert len(reads) == 2
    settled = await job_row(session, job)
    assert (settled["status"], settled["attempts"], settled["run_after"]) == ("failed", 2, datetime.fromtimestamp((t1 + 60 * 60_000) / 1000, UTC))
    assert len(claims) == 2
    # A retry is a warning; nothing gave up.
    assert logged.error == []
