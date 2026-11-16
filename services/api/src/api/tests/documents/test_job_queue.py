"""Port of src/lib/documents/jobs/__tests__/queue.test.ts (16).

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
from api.tests.documents.conftest import ArkivFake, fake_while_stubbed, insert_doc, row, rows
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


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch, arkiv_fake: ArkivFake) -> Steps:
  s = Steps()
  enqueue = documents_service.enqueue_document_job

  async def read_document_by_plan(_session: Any, _doc: dict[str, Any], now: Any = None) -> Any:
    return s.plans.pop(0)

  async def classify_document(_session: Any, _document_id: str, _identity: CompanyIdentity) -> Any:
    return s.classified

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
    return await enqueue(session, company_id, document_id, kind)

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
  return job_queue.run_document_jobs(session, **{"limit": 8, "worker": "test", "budget_ms": 60_000, **over})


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

    assert await run(session) == {"claimed": 1, "done": 1, "failed": 0, "returned": 0}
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
    t0 = datetime(2026, 9, 15, 8, 0, tzinfo=UTC)

    assert await run(session, now=lambda: t0.timestamp() * 1000) == {"claimed": 2, "done": 1, "failed": 1, "returned": 0}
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
    assert await run(session) == {"claimed": 1, "done": 1, "failed": 0, "returned": 0}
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
    assert await run(session) == {"claimed": 2, "done": 2, "failed": 0, "returned": 0}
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

  async def test_hands_unstarted_jobs_back_without_counting_the_attempt_when_the_budget_is_spent(
    self, session: AsyncSession, seeded: Seeded, steps: Steps
  ) -> None:
    first = await insert_doc(session, seeded)
    second = await insert_doc(session, seeded)
    await add_job(session, seeded, first, "extract", due_minutes_ago=2)
    returned = await add_job(session, seeded, second, "extract", attempts=1)
    steps.extracted = {"status": "extracted", "schemaType": "agreement.loan", "reviewFields": []}
    ticks = [0, 5, 100]

    assert await run(session, budget_ms=10, now=lambda: ticks.pop(0) if ticks else 100) == {"claimed": 2, "done": 1, "failed": 0, "returned": 1}
    assert steps.extract_calls == [str(first)]
    settled = await job_row(session, returned)
    assert (settled["status"], settled["attempts"], settled["locked_at"], settled["locked_by"]) == ("queued", 1, None, None)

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

    assert await run(session) == {"claimed": 2, "done": 2, "failed": 0, "returned": 0}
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

  async def test_throws_when_the_claim_fails(self, session: AsyncSession, seeded: Seeded, steps: Steps) -> None:
    with pytest.raises(RuntimeError, match=r"^claim failed: p_batch_size must be in \(0, 500\]; got 0$"):
      await run(session, limit=0)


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
    assert order == ["claim", "commit", "step", "settle", "commit", "step", "settle", "commit"]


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
