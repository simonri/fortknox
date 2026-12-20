"""Port of src/lib/documents/classify/__tests__/set-type.test.ts (7): setDocumentTypeByPerson, the one service behind
Dokument's "Ändra typ", an approved gnubok_set_document_type and the doc_type of an MCP upload.

The classifier and the job queue are real (the TS mocked recordHumanClassification and enqueueDocumentJob), so the
cases assert the rows they write; arkiv's withdrawal is replaced as the TS mocked it.
"""

from typing import Any
from uuid import UUID

import pytest
from api.arkiv import service as arkiv
from api.documents.classify.set_type import SetDocumentTypeOutcome, set_document_type_by_person
from api.tests.documents.conftest import ArkivFake, insert_classification, insert_doc, row, rows, seed
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Withdrawer:
  def __init__(self) -> None:
    self.calls: list[tuple[str, str, str]] = []
    self.answers: list[arkiv.WithdrawOutcome] = []

  async def __call__(self, session: Any, document_id: str, new_doc_type: str, reason: str) -> arkiv.WithdrawOutcome:
    self.calls.append((document_id, new_doc_type, reason))
    return self.answers.pop(0) if self.answers else arkiv.WithdrawOutcome(status="skipped", reason="no_agreement")


@pytest.fixture
def withdraw(monkeypatch: pytest.MonkeyPatch, arkiv_fake: ArkivFake) -> Withdrawer:
  arkiv_fake.brain = True
  fake = Withdrawer()
  monkeypatch.setattr(arkiv, "withdraw_derived_agreement", fake)
  return fake


async def set_type(session: AsyncSession, tenant: Seeded, doc: UUID) -> SetDocumentTypeOutcome:
  return await set_document_type_by_person(session, company_id=tenant.company_id, document_id=str(doc), user_id=tenant.user_id, doc_type="minutes.board")


async def jobs(session: AsyncSession, doc: UUID) -> list[tuple[str, str]]:
  return [(r["kind"], r["status"]) for r in await rows(session, "SELECT kind, status FROM document_jobs WHERE document_id = :d ORDER BY kind", d=doc)]


async def current(session: AsyncSession, doc: UUID) -> dict[str, Any] | None:
  return await row(session, "SELECT doc_type, decided_by, relevance FROM document_classifications WHERE document_id = :d AND is_current", d=doc)


class TestSetDocumentTypeByPerson:
  async def test_records_a_persons_type_re_extracts_under_the_brain_and_answers_the_type_it_replaced(
    self, session: AsyncSession, tenant: Seeded, withdraw: Withdrawer
  ) -> None:
    doc = await insert_doc(session, tenant)
    out = await set_type(session, tenant, doc)
    assert out == SetDocumentTypeOutcome(status="set", document_id=str(doc), doc_type="minutes.board", previous_doc_type=None, withdrawn_agreement_id=None)
    assert await current(session, doc) == {"doc_type": "minutes.board", "decided_by": "human", "relevance": "relevant"}
    assert await jobs(session, doc) == [("extract", "queued")]

  async def test_looks_the_document_up_in_the_given_company_only(self, session: AsyncSession, tenant: Seeded, withdraw: Withdrawer) -> None:
    """Another company's document is not found and nothing is written."""
    foreign = await insert_doc(session, await seed(session, name="Annat AB"))
    assert await set_type(session, tenant, foreign) == SetDocumentTypeOutcome(status="not_found")
    assert withdraw.calls == []
    assert await current(session, foreign) is None

  async def test_keeps_the_old_type_when_the_withdrawal_of_what_it_derived_fails(self, session: AsyncSession, tenant: Seeded, withdraw: Withdrawer) -> None:
    doc = await insert_doc(session, tenant, doc_type="agreement.loan")
    withdraw.answers = [arkiv.WithdrawOutcome(status="error", reason="agreement delete failed: boom")]
    assert await set_type(session, tenant, doc) == SetDocumentTypeOutcome(status="error", reason="agreement delete failed: boom")
    assert await current(session, doc) is None
    assert await jobs(session, doc) == []

  async def test_names_the_agreement_it_withdrew_and_the_type_before(self, session: AsyncSession, tenant: Seeded, withdraw: Withdrawer) -> None:
    doc = await insert_doc(session, tenant, doc_type="agreement.loan")
    withdraw.answers = [arkiv.WithdrawOutcome(status="withdrawn", agreement_id="agr-1", facts=2, deadlines=1)]
    out = await set_type(session, tenant, doc)
    assert (out.status, out.previous_doc_type, out.withdrawn_agreement_id) == ("set", "agreement.loan", "agr-1")
    assert withdraw.calls[0][:2] == (str(doc), "minutes.board") and "minutes.board" in withdraw.calls[0][2]

  async def test_answers_the_type_a_booked_document_showed_when_its_period_lock_kept_the_type_on_the_classification(
    self, session: AsyncSession, tenant: Seeded, withdraw: Withdrawer
  ) -> None:
    entry = await insert_posted_journal_entry(session, tenant, voucher_number=1, lines=(Line("1930", debit_amount=100), Line("3001", credit_amount=100)))
    doc = await insert_doc(session, tenant, journal_entry_id=entry)
    await insert_classification(session, tenant, doc, doc_type="receipt")
    out = await set_type(session, tenant, doc)
    assert (out.status, out.previous_doc_type) == ("set", "receipt")

  async def test_answers_an_error_when_the_classification_is_not_saved_and_queues_no_extraction(
    self, session: AsyncSession, tenant: Seeded, withdraw: Withdrawer
  ) -> None:
    doc = await insert_doc(session, tenant)
    await session.execute(
      text("""
        CREATE FUNCTION pg_temp.refuse_classification() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'boom'; END $$
      """)
    )
    await session.execute(
      text("CREATE TRIGGER refuse_classification BEFORE INSERT ON document_classifications FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse_classification()")
    )
    assert await set_type(session, tenant, doc) == SetDocumentTypeOutcome(status="error", reason="insert failed: boom")
    assert await jobs(session, doc) == []

  async def test_queues_no_extraction_for_a_company_outside_the_brain_rollout(
    self, session: AsyncSession, tenant: Seeded, withdraw: Withdrawer, arkiv_fake: ArkivFake
  ) -> None:
    arkiv_fake.brain = False
    doc = await insert_doc(session, tenant)
    assert (await set_type(session, tenant, doc)).status == "set"
    assert await jobs(session, doc) == []
