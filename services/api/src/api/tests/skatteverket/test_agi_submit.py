"""Port of src/extensions/general/skatteverket/__tests__/agi-submit.test.ts: the one AGI "skicka för signering" chain behind the panel's
one-click route and MCP approval. The run, its declaration and the period record are real rows; Skatteverket and the generator are faked.
What the doors make of the chain is in test_agi_step_routes.py."""

from typing import Any

import pytest
from api.salary.agi.generate_declaration import AgiDeclarationResult
from api.skatteverket import agi_submit
from api.skatteverket.agi_submit import (
  AgiSentForSigning,
  AgiSigningLink,
  AgiStepFailure,
  AgiUnderlagPosted,
  PollPatience,
  create_agi_signing_link,
  submit_agi_chain,
  submit_agi_underlag,
)
from api.skatteverket.declaration_prep import AgiRefreshed, build_agi_underlag
from api.tests.skatteverket.agi_run import AgiRun, insert_agi_declaration, insert_salary_run
from api.tests.skatteverket.doors import REDOVISARE
from api.tests.skatteverket.world import answer
from sqlalchemy import text

pytestmark = pytest.mark.asyncio


async def chain(agi: AgiRun, patience: PollPatience | None = None) -> AgiSentForSigning | AgiStepFailure:
  return await submit_agi_chain(agi.doors.context(), agi.run_id, patience)


async def underlag(agi: AgiRun) -> AgiUnderlagPosted | AgiStepFailure:
  return await submit_agi_underlag(agi.doors.context(), agi.run_id)


async def record(agi: AgiRun) -> dict[str, Any] | None:
  state = await agi.doors.state("agi_submission_202606")
  return {key: value for key, value in state.items() if key != "updatedAt"} if state else None


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> list[str]:
  """The statuses the period record was given, in order."""
  written: list[str] = []
  store = agi_submit._store_state

  async def storing(ctx: Any, target: Any, status: str, **rest: Any) -> None:
    written.append(status)
    await store(ctx, target, status, **rest)

  monkeypatch.setattr(agi_submit, "_store_state", storing)
  return written


class TestAFreshUnderlagNeverAStaleStoredOne:
  """issue #69"""

  async def test_regenerates_the_underlag_before_it_reads_and_posts_it(self, agi: AgiRun) -> None:
    agi.xml = "<Skatteverket>fresh</Skatteverket>"
    assert isinstance(await underlag(agi), AgiUnderlagPosted)
    assert (agi.generated, agi.calls_at_generation) == (1, [0])
    assert agi.posted() == ["<Skatteverket>fresh</Skatteverket>"]
    [audited] = [row for row in await agi.doors.world.audit(agi.doors.company_id) if row["endpoint"] == "agi/submit"]
    assert (audited["ag_registered_id"], audited["redovisningsperiod"]) == (REDOVISARE, "202606")

  @pytest.mark.parametrize(("outcome", "regenerated"), [("replaced", True), ("unchanged", False), ("filed", False), ("skipped", False)])
  async def test_only_a_replaced_xml_answers_underlag_regenerated(
    self, agi: AgiRun, monkeypatch: pytest.MonkeyPatch, outcome: Any, regenerated: bool
  ) -> None:
    async def refreshed(*_: Any) -> AgiRefreshed:
      return AgiRefreshed(outcome)

    monkeypatch.setattr(agi_submit, "refresh_agi_underlag", refreshed)
    step, sent = await underlag(agi), await chain(agi)
    assert isinstance(step, AgiUnderlagPosted)
    assert isinstance(sent, AgiSentForSigning)
    assert (step.underlag_regenerated, sent.posted.underlag_regenerated) == (regenerated, regenerated)

  async def test_stops_at_a_refused_regeneration(self, agi: AgiRun) -> None:
    details = {"message": "AGI kräver telefon.", "missing_fields": ["telefon"]}
    agi.refusal = AgiDeclarationResult(ok=False, code="AGI_INCOMPLETE_DATA", status=400, details=details)
    assert await chain(agi) == AgiStepFailure("AGI_INCOMPLETE_DATA", 400, False, "AGI kräver telefon.", details)
    assert agi.doors.skv.calls == []
    assert (await agi.status(), await record(agi)) == ("generated", None)


class TestSubmitAgiChain:
  async def test_posts_checks_and_locks_then_flips_only_this_runs_declaration(self, agi: AgiRun) -> None:
    other = await insert_agi_declaration(agi.doors, month=5, run_id=await insert_salary_run(agi.doors, month=5))
    sent = await chain(agi)
    assert isinstance(sent, AgiSentForSigning)
    assert sent.link == AgiSigningLink("https://skatteverket.se/sign", "LOCKED_FOR_SIGNING")
    assert (sent.posted.target.arbetsgivare, sent.posted.target.period, sent.posted.inlamning_id) == (REDOVISARE, "202606", 42)
    assert sent.posted.underlag_regenerated is False
    assert [call.query for call in agi.signing_calls()] == [{"lasPeriod": "true"}]
    assert await agi.status() == "pending_signature"
    assert await _status(agi, other) == "generated"

  @pytest.mark.parametrize("status", ["pending_signature", "submitted", "exported"])
  async def test_the_flip_leaves_a_declaration_that_is_neither_generated_nor_rejected(self, agi: AgiRun, status: str) -> None:
    await agi.doors.session.execute(text("UPDATE agi_declarations SET status = :s WHERE id = :id"), {"s": status, "id": agi.declaration_id})
    target = await build_agi_underlag(agi.doors.session, agi.doors.company_id, agi.run_id)
    assert isinstance(await create_agi_signing_link(agi.doors.context(), target), AgiSigningLink)
    assert await agi.status() == status

  async def test_polls_a_processing_kontroll_as_many_times_as_the_caller_allows(self, agi: AgiRun) -> None:
    agi.doors.skv.on("/kontrollresultat", answer({"status": "PROCESSING"}))
    failed = await chain(agi, PollPatience(extra_polls=7))
    assert len(agi.doors.skv.to("/kontrollresultat")) == 8
    assert isinstance(failed, AgiStepFailure)
    assert (failed.code, failed.recoverable) == ("SKATTEVERKET_PROCESSING", True)
    assert agi.signing_calls() == []
    assert await agi.status() == "generated"

  async def test_marks_the_declaration_rejected_on_a_refusal_at_kontroll_with_the_report(self, agi: AgiRun) -> None:
    agi.doors.skv.on("/kontrollresultat", answer({"status": "DONE_REJECTED"}))
    failed = await chain(agi)
    assert isinstance(failed, AgiStepFailure)
    assert (failed.code, failed.http_status, failed.recoverable) == ("AGI_KONTROLL_REJECTED", 422, False)
    assert failed.details == {"kontrollrapport": {"kontrollresultat_status": "DONE_REJECTED"}}
    assert await agi.status() == "rejected"
    assert agi.signing_calls() == []

  async def test_records_the_refusal_in_the_period_record_with_the_first_message_masked(self, agi: AgiRun, records: list[str]) -> None:
    """PH 217: the record kept saying underlag_submitted, so the panel offered the signing step for a refused underlag."""
    said = "Det angivna elementnamnet är inte giltigt för 190001010000"
    rapport = {"bearbetningsfel": [], "valideringsfel": [{"felmeddelande": said}], "redovisningsperioder": []}
    agi.doors.skv.on("/kontrollresultat", answer({"status": "DONE_REJECTED", "kontrollrapport": rapport}))
    await chain(agi)
    assert records == ["underlag_submitted", "underlag_rejected"]
    assert await record(agi) == {
      "status": "underlag_rejected",
      "arbetsgivare": REDOVISARE,
      "period": "202606",
      "salaryRunId": agi.run_id,
      "inlamningId": 42,
      "meddelande": "Det angivna elementnamnet är inte giltigt för 19000101-XXXX",
    }

  async def test_leaves_the_period_record_at_underlag_submitted_when_kontroll_accepts(self, agi: AgiRun, records: list[str]) -> None:
    assert isinstance(await underlag(agi), AgiUnderlagPosted)
    assert records == ["underlag_submitted"]
    stored = await record(agi)
    assert stored is not None
    assert (stored["status"], stored["salaryRunId"]) == ("underlag_submitted", agi.run_id)

  async def test_refuses_incorrect_data_at_granskning_without_flipping_the_declaration(self, agi: AgiRun) -> None:
    agi.doors.skv.on("/skapaGranskningsunderlag", answer({"tillstand": "INCORRECT_DATA", "link": "", "meddelande": "Fel i underlaget"}))
    assert await chain(agi) == AgiStepFailure("AGI_GRANSKNING_INCORRECT", 422, False, "Fel i underlaget")
    assert await agi.status() == "generated"

  async def test_stops_at_a_refused_underlag_before_any_kontroll_read(self, agi: AgiRun) -> None:
    agi.doors.skv.on("/underlag", answer({"kod": 12, "meddelandeTillAnvandare": "Ogiltig XML"}, 400))
    failed = await chain(agi)
    assert isinstance(failed, AgiStepFailure)
    assert (failed.code, failed.http_status, failed.recoverable) == ("SKATTEVERKET_SUBMIT_REJECTED", 400, False)
    assert "Ogiltig XML" in failed.error
    assert agi.doors.skv.to("/kontrollresultat") == []


class TestTheStepsOnTheirOwn:
  async def test_the_underlag_step_stops_after_kontroll_with_the_run_it_posted_for(self, agi: AgiRun) -> None:
    agi.doors.skv.on("/kontrollresultat", answer({"status": "DONE_SUCCESS"}))
    target = await build_agi_underlag(agi.doors.session, agi.doors.company_id, agi.run_id)
    assert (target.salary_run_id, target.arbetsgivare, target.period_year, target.period_month) == (agi.run_id, REDOVISARE, 2026, 6)
    assert await underlag(agi) == AgiUnderlagPosted(target, 42, None, underlag_regenerated=False)
    assert agi.signing_calls() == []
    assert await agi.status() == "generated"

  async def test_the_underlag_step_carries_skatteverkets_felkod_for_the_log_outside_details(self, agi: AgiRun) -> None:
    agi.doors.skv.on("/underlag", answer({"kod": 12, "meddelandeTillAnvandare": "Ogiltig XML"}, 400))
    failed = await underlag(agi)
    assert isinstance(failed, AgiStepFailure)
    assert (failed.code, failed.skv_kod, failed.details) == ("SKATTEVERKET_SUBMIT_REJECTED", 12, None)

  async def test_a_draft_still_being_received_is_recoverable_without_a_flip(self, agi: AgiRun) -> None:
    agi.doors.skv.on("/skapaGranskningsunderlag", answer({"tillstand": "RECEIVING", "link": "", "meddelande": None}))
    target = await build_agi_underlag(agi.doors.session, agi.doors.company_id, agi.run_id)
    failed = await create_agi_signing_link(agi.doors.context(), target)
    assert isinstance(failed, AgiStepFailure)
    assert (failed.code, failed.recoverable) == ("SKATTEVERKET_PROCESSING", True)
    assert await agi.status() == "generated"


async def _status(agi: AgiRun, declaration_id: str) -> str:
  return str((await agi.doors.session.execute(text("SELECT status FROM agi_declarations WHERE id = :id"), {"id": declaration_id})).scalar_one())
