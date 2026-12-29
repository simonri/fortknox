"""Port of src/lib/import/__tests__/sie-live-corrections.test.ts (14 cases). PH 223: replacing or undoing an SIE import was
refused with the generic CONFLICT when a verifikat of the import had been corrected after it; the refusal now names each
imported verifikat with its live correction and says what to do. The corrections, and the RPC that refuses, are real."""

import re
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.common.errors import error_response
from api.common.user_facing import user_facing_code
from api.sie import import_jobs
from api.sie.import_jobs import SIEJobDatabaseError, job_database_error, name_live_corrections, request_sie_job_action
from api.sie.job_actions import request_sie_import_action
from api.sie.live_corrections import LiveCorrection, find_live_corrections, live_correction_sentence
from api.tests.bookkeeping.sie_jobs import SieJob
from api.tests.fixtures.pg import Seeded, commit_checks, insert_company, insert_user, seed_company
from api.tests.import_export.arcim import insert_sie_import, json_of
from api.tests.import_export.sie_job_kit import finish_one, started_job
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

LIVE = "SIE undo requires review: an imported voucher has a live correction"
TWO = [LiveCorrection("D980", "D1471"), LiveCorrection("D990", "D1473")]


class Ledger:
  """Verifikat headers and what they correct, written past the guards: only the chain matters here."""

  def __init__(self, session: AsyncSession, s: Seeded, import_id: str) -> None:
    self.session, self.s, self.import_id = session, s, import_id
    self.ordinal = 0

  async def entry(self, voucher: str, corrects: UUID | None = None, *, imported: bool = False, status: str = "posted") -> UUID:
    entry_id, self.ordinal = uuid4(), self.ordinal + 1
    await self.session.execute(text("ALTER TABLE journal_entries DISABLE TRIGGER USER"))
    await self.session.execute(
      text(
        """INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_series, voucher_number, entry_date, description,
             source_type, status, correction_of_id, import_batch_id, source_ordinal, source_content_hash)
           VALUES (:id, :u, :c, :p, :series, :number, '2026-02-01', 'Synthetic', :source, :status, :corrects, CAST(:batch AS uuid),
             CASE WHEN CAST(:batch AS uuid) IS NOT NULL THEN CAST(:ordinal AS int) END, CASE WHEN CAST(:batch AS uuid) IS NOT NULL THEN repeat('a', 64) END)"""
      ),
      {
        "id": entry_id,
        "u": self.s.user_id,
        "c": self.s.company_id,
        "p": self.s.fiscal_period_id,
        "series": voucher[0],
        "number": int(voucher[1:]),
        "source": "import" if imported else "manual",
        "status": status,
        "corrects": corrects,
        "batch": self.import_id if imported else None,
        "ordinal": self.ordinal,
      },
    )
    await self.session.execute(text("ALTER TABLE journal_entries ENABLE TRIGGER USER"))
    return entry_id

  async def corrected(self) -> None:
    """D980 corrected once (D1471). D990 corrected twice: D1472 was itself corrected by D1473, so only D1473 is live. A5
    corrects a hand-booked A4 and D20 belongs to the import itself: neither stops the import."""
    await self.entry("D1473", await self.entry("D1472", await self.entry("D990", imported=True), status="reversed"))
    await self.entry("D1471", await self.entry("D980", imported=True))
    await self.entry("A5", await self.entry("A4"))
    await self.entry("D20", await self.entry("D19", imported=True), imported=True)

  async def found(self) -> list[LiveCorrection]:
    return await find_live_corrections(self.session, self.s.company_id, self.import_id)


@pytest_asyncio.fixture
async def ledger(session: AsyncSession) -> Ledger:
  s = await seed_company(session)
  return Ledger(session, s, await insert_sie_import(session, s.company_id, s.user_id))


@pytest.mark.asyncio
class TestFindLiveCorrections:
  async def test_names_each_imported_verifikat_with_its_live_correction_at_any_depth(self, ledger: Ledger) -> None:
    await ledger.corrected()
    assert await ledger.found() == TWO
    # Company scoped.
    stranger = await insert_company(ledger.session, await insert_user(ledger.session))
    assert await find_live_corrections(ledger.session, stranger, ledger.import_id) == []

  async def test_a_correction_that_is_the_imports_own_or_no_longer_live_is_none(self, ledger: Ledger) -> None:
    await ledger.entry("D20", await ledger.entry("D19", imported=True), imported=True)
    await ledger.entry("D30", await ledger.entry("D18", imported=True), status="reversed")
    assert await ledger.found() == []

  async def test_names_a_draft_correction_without_a_number(self, ledger: Ledger) -> None:
    await ledger.entry("D0", await ledger.entry("D980", imported=True), status="draft")
    assert await ledger.found() == [LiveCorrection("D980", None)]


class TestLiveCorrectionSentence:
  def test_says_for_a_replacement_what_collides_why_and_what_to_do(self) -> None:
    sentence = live_correction_sentence(TWO, "replace")
    assert sentence == (
      "Den tidigare importen av räkenskapsåret kan inte ersättas: verifikat från importen har rättats efter importen "
      + "(D980 med rättelse D1471, D990 med rättelse D1473). Rättelserna skulle ligga kvar och räknas dubbelt bredvid den nya importen. "
      + "Återför rättelserna först (öppna verifikationen under Bokföring > Verifikationer och välj Återför (storno)), "
      + "och importera sedan året igen. Vill du behålla rättelserna, behåll den tidigare importen av året."
    )
    assert not re.search("[\u2013\u2014]", sentence)

  def test_words_an_undo_as_an_undo(self) -> None:
    assert re.fullmatch(r"Importen kan inte ångras: .* och ångra sedan importen\.", live_correction_sentence(TWO, "undo"))

  def test_names_five_and_counts_the_rest(self) -> None:
    sentence = live_correction_sentence([LiveCorrection(f"D{n}", f"D{n + 100}") for n in range(1, 9)], "replace")
    assert "D5 med rättelse D105 och 3 till)" in sentence
    assert "D6 med" not in sentence

  def test_names_a_draft_correction_as_a_draft(self) -> None:
    assert "(D980 med en rättelse som är ett utkast)" in live_correction_sentence([LiveCorrection("D980", None)], "undo")


async def corrected_import(session: AsyncSession) -> SieJob:
  """A completed import of one verifikat, A1, that D1471 has corrected since."""
  job = await started_job(session)
  await finish_one(job)
  imported = await session.scalar(text("SELECT id FROM journal_entries WHERE import_batch_id = :i"), {"i": job.id})
  await commit_checks(session)
  await Ledger(session, job.s, str(job.id)).entry("D1471", imported)
  return job


NAMED = live_correction_sentence([LiveCorrection("A1", "D1471")], "undo")


@pytest.fixture
def unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
  async def statement_fails(session: AsyncSession, *_args: Any) -> None:
    await session.execute(text("SELECT 1 / 0"))

  monkeypatch.setattr(import_jobs, "find_live_corrections", statement_fails)


@pytest.mark.asyncio
class TestTheRefusal:
  async def test_gets_its_own_code_instead_of_conflict(self) -> None:
    error = job_database_error(LIVE, "55000")
    assert (error.code, error.pg_code) == ("SIE_IMPORT_HAS_LIVE_CORRECTION", "55000")
    # Without names the registry's Swedish sentence answers, never the raw one.
    assert user_facing_code(error) is None

  async def test_leaves_every_other_refusal_as_it_came_without_a_read(self) -> None:
    untouched: Any = None
    error = job_database_error("Another SIE execution must finish before undo", "55000")
    assert await name_live_corrections(error, untouched, "company-1", "import-1", "undo") is error

  async def test_keeps_the_code_and_the_static_sentence_when_the_read_fails(self, session: AsyncSession, unreadable: None) -> None:
    error = job_database_error(LIVE, "55000")
    named = await name_live_corrections(error, session, uuid4(), uuid4(), "replace")
    assert named is error
    body = json_of(error_response(named, structlog.get_logger(), request_id="req-1"))
    assert body["error"]["code"] == "SIE_IMPORT_HAS_LIVE_CORRECTION"
    assert "Återför rättelserna först" in body["error"]["message"]
    assert await session.scalar(text("SELECT 1")) == 1

  async def test_keeps_the_code_without_the_import_id(self) -> None:
    """A first import, not a replacement."""
    untouched: Any = None
    error = job_database_error(LIVE, "55000")
    assert await name_live_corrections(error, untouched, "company-1", None, "replace") is error

  async def test_answers_a_refused_undo_with_a_409_that_names_the_verifikat(self, session: AsyncSession) -> None:
    job = await corrected_import(session)
    with pytest.raises(SIEJobDatabaseError) as refused:
      await request_sie_job_action(session, job.s.company_id, job.s.user_id, str(job.id), "undo")
    assert user_facing_code(refused.value) == "SIE_IMPORT_HAS_LIVE_CORRECTION"
    response = error_response(refused.value, structlog.get_logger(), request_id="req-1")
    assert response.status_code == 409
    error = json_of(response)["error"]
    assert (error["code"], error["message"]) == ("SIE_IMPORT_HAS_LIVE_CORRECTION", NAMED)


@pytest.mark.asyncio
class TestTheUndoOperation:
  """v1 imports.sie.undo and the staged gnubok_undo_sie_import keep their documented code and carry the named sentence."""

  @staticmethod
  async def undo(session: AsyncSession) -> tuple[Any, ...]:
    job = await corrected_import(session)
    outcome = await request_sie_import_action(session, job.s.company_id, job.s.user_id, str(job.id), "undo")
    return outcome.ok, outcome.code, outcome.message_sv, outcome.details

  async def test_answers_action_conflict_with_the_sentence_that_names_the_verifikat(self, session: AsyncSession) -> None:
    assert await self.undo(session) == (False, "SIE_IMPORT_ACTION_CONFLICT", NAMED, {"reason": LIVE})

  async def test_keeps_the_registry_sentence_when_the_verifikat_cannot_be_named(self, session: AsyncSession, unreadable: None) -> None:
    assert await self.undo(session) == (False, "SIE_IMPORT_ACTION_CONFLICT", None, {"reason": LIVE})
