"""Ports of src/extensions/general/skatteverket/__tests__/agi-step-routes.test.ts and payload-logging.test.ts' AGI cases. The run,
its declaration and the stored state are real rows; the generator and Skatteverket are handed in."""

import json
from typing import Any

import pytest
from api.salary.agi.generate_declaration import AgiDeclarationResult
from api.skatteverket.extension import skatteverket_extension
from api.tests.skatteverket.agi_run import KONTROLL_WITH_WARNING, SIGNING, AgiRun
from api.tests.skatteverket.doors import REDOVISARE, Doors
from api.tests.skatteverket.world import answer
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

POSTING = pytest.mark.parametrize("path", ["/agi/send-for-signing", "/agi/submit"])


async def post(agi: AgiRun, path: str, body: Any = None) -> tuple[int, Any]:
  return await agi.doors.call("POST", path, {"salaryRunId": agi.run_id} if body is None else body)


async def stored(agi: AgiRun) -> dict[str, Any]:
  state = await agi.doors.state("agi_submission_202606")
  return {key: value for key, value in state.items() if key != "updatedAt"}


@pytest.mark.parametrize("path", ["/agi/send-for-signing", "/agi/submit", "/agi/granskningsunderlag"])
async def test_answers_400_without_a_salary_run_id(agi: AgiRun, path: str) -> None:
  status, body = await post(agi, path, {})
  assert status == 400
  assert "salaryRunId" in body["error"]
  assert agi.doors.skv.calls == []


@POSTING
class TestRegeneration:
  async def test_regenerates_the_runs_underlag_before_posting_it(self, agi: AgiRun, path: str) -> None:
    agi.xml = "<Skatteverket>fresh</Skatteverket>"
    assert (await post(agi, path))[0] == 200
    assert (agi.generated, agi.calls_at_generation) == (1, [0])
    assert agi.posted() == ["<Skatteverket>fresh</Skatteverket>"]

  async def test_answers_underlag_regenerated_when_the_stored_xml_was_replaced(self, agi: AgiRun, path: str) -> None:
    agi.xml = "<Skatteverket>fresh</Skatteverket>"
    _, body = await post(agi, path)
    assert body["data"]["underlag_regenerated"] is True

  async def test_says_nothing_of_a_regeneration_when_the_stored_xml_was_unchanged(self, agi: AgiRun, path: str) -> None:
    _, body = await post(agi, path)
    assert "underlag_regenerated" not in body["data"]


class TestSteps:
  async def test_send_for_signing_answers_the_link_the_state_and_the_period(self, agi: AgiRun) -> None:
    _, body = await post(agi, "/agi/send-for-signing")
    assert body["data"] == {"signing_url": "https://skatteverket.se/sign", "tillstand": "LOCKED_FOR_SIGNING", "period": "202606"}
    assert await agi.status() == "pending_signature"

  async def test_granskningsunderlag_regenerates_nothing(self, agi: AgiRun) -> None:
    assert (await post(agi, "/agi/granskningsunderlag"))[0] == 200
    assert agi.generated == 0

  async def test_a_refused_regeneration_answers_its_sentence_and_posts_nothing(self, agi: AgiRun) -> None:
    agi.refusal = AgiDeclarationResult(ok=False, code="AGI_PERIOD_CONFLICT", status=409)
    status, body = await post(agi, "/agi/send-for-signing")
    assert (status, body["code"]) == (409, "AGI_PERIOD_CONFLICT")
    assert "redovisningsperiod" in body["error"]
    assert agi.doors.skv.calls == []
    assert await agi.status() == "generated"

  async def test_submit_posts_waits_for_kontroll_and_returns_the_masked_findings(self, agi: AgiRun) -> None:
    status, body = await post(agi, "/agi/submit")
    assert (status, body["data"]["inlamningId"]) == (200, 42)
    assert body["data"]["kontrollrapport"]["redovisningsperioder"][0]["kontrollfel"][0]["felstatus"] == "ARENDE"
    assert "199001011234" not in json.dumps(body)
    assert agi.signing_calls() == []

  async def test_a_refusal_at_kontroll_answers_the_report_and_marks_the_run_rejected(self, agi: AgiRun) -> None:
    other = await agi.doors.world.insert(
      "agi_declarations",
      company_id=agi.doors.company_id,
      user_id=agi.doors.world.user.id,
      period_year=2026,
      period_month=5,
      xml_content="<x/>",
      individuppgifter="[]",
      status="generated",
    )
    agi.doors.skv.on("/kontrollresultat", answer({**KONTROLL_WITH_WARNING, "status": "DONE_REJECTED"}))
    status, body = await post(agi, "/agi/submit")
    assert (status, body["code"]) == (422, "AGI_KONTROLL_REJECTED")
    assert body["details"]["kontrollrapport"]
    assert await agi.status() == "rejected"
    assert (await agi.doors.session.execute(text("SELECT status FROM agi_declarations WHERE id = :id"), {"id": other})).scalar_one() == "generated"
    assert (await stored(agi))["status"] == "underlag_rejected"

  async def test_a_kontroll_still_processing_is_a_409_never_a_success(self, agi: AgiRun) -> None:
    agi.doors.skv.on("/kontrollresultat", answer({"status": "PROCESSING"}))
    status, body = await post(agi, "/agi/submit")
    assert (status, body["code"]) == (409, "SKATTEVERKET_PROCESSING")
    assert len(agi.doors.skv.to("/kontrollresultat")) == 8
    assert agi.waits == [1] * 7

  async def test_granskningsunderlag_locks_the_runs_period_and_flips_only_that_run(self, agi: AgiRun) -> None:
    status, body = await post(agi, "/agi/granskningsunderlag")
    assert status == 200
    assert body["data"] == {"link": "https://skatteverket.se/sign", "tillstand": "LOCKED_FOR_SIGNING"}
    [call] = agi.signing_calls()
    assert (REDOVISARE in call.path, "202606" in call.path) == (True, True)
    assert call.query == {"lasPeriod": "true"}
    assert await agi.status() == "pending_signature"
    assert agi.posted() == []

  async def test_granskningsunderlag_refuses_incorrect_data_with_the_sentence_and_no_flip(self, agi: AgiRun) -> None:
    refused = {"tillstand": "INCORRECT_DATA", "link": "https://skatteverket.se/felrapport", "meddelande": "Fel i underlaget"}
    agi.doors.skv.on("/skapaGranskningsunderlag", answer(refused))
    assert await post(agi, "/agi/granskningsunderlag") == (422, {"error": "Fel i underlaget", "code": "AGI_GRANSKNING_INCORRECT"})
    assert await agi.status() == "generated"

  async def test_has_no_kontrollresultat_route_left(self) -> None:
    assert "/agi/kontrollresultat" not in {route.path for route in skatteverket_extension.api_routes or []}

  async def test_parity_the_two_advanced_steps_write_what_the_one_click_chain_writes(self, agi: AgiRun) -> None:
    async def written() -> tuple[str, dict[str, Any]]:
      return await agi.status(), await stored(agi)

    _, chain = await post(agi, "/agi/send-for-signing")
    by_chain = await written()
    await agi.doors.session.execute(text("UPDATE agi_declarations SET status = 'generated' WHERE id = :id"), {"id": agi.declaration_id})
    await agi.doors.session.execute(text("DELETE FROM extension_data WHERE company_id = :c"), {"c": agi.doors.company_id})

    assert (await post(agi, "/agi/submit"))[0] == 200
    _, link = await post(agi, "/agi/granskningsunderlag")
    assert link["data"]["link"] == chain["data"]["signing_url"]
    assert await written() == by_chain
    assert by_chain[1] == {
      "status": "awaiting_signing",
      "arbetsgivare": REDOVISARE,
      "period": "202606",
      "signeringslank": SIGNING["link"],
      "tillstand": "LOCKED_FOR_SIGNING",
      "meddelande": None,
    }


PERSONNUMMER = "191212121212"


class TestPayloadLogging:
  async def test_submit_logs_nothing_personal_on_success(self, agi: AgiRun) -> None:
    agi.xml = f"<Skatteverket>{PERSONNUMMER}</Skatteverket>"
    assert (await post(agi, "/agi/submit"))[0] == 200
    assert len(agi.posted()) == 1
    assert PERSONNUMMER not in agi.doors.logged()

  async def test_submit_logs_only_the_status_and_kod_when_skatteverket_refuses(self, agi: AgiRun) -> None:
    agi.doors.skv.on("/underlag", answer({"kod": "FEL_01", "meddelandeTillAnvandare": f"Ogiltig arbetsgivare {PERSONNUMMER}"}, 400))
    assert (await post(agi, "/agi/submit"))[0] == 400
    assert [fields for _, fields in agi.doors.log.calls["error"]] == [{"status": 400, "kod": "FEL_01"}]
    assert PERSONNUMMER not in agi.doors.logged()


class TestStatus:
  async def test_reads_the_local_record_without_calling_skatteverket(self, doors: Doors, agi: AgiRun) -> None:
    await post(agi, "/agi/send-for-signing")
    asked = len(doors.skv.calls)
    status, body = await doors.call("GET", "/agi/status", query={"period": "202606"})
    assert (status, body["data"]["signeringslank"]) == (200, SIGNING["link"])
    assert len(doors.skv.calls) == asked

  async def test_a_missing_period_is_a_400(self, doors: Doors) -> None:
    assert await doors.call("GET", "/agi/status") == (400, {"error": "Saknar parameter: period"})


class TestUnlock:
  async def test_releases_the_period_and_forgets_its_signing_link(self, doors: Doors, agi: AgiRun) -> None:
    await post(agi, "/agi/send-for-signing")
    doors.skv.on("/lasUpp", answer({"tillstand": "UNLOCKED"}))
    status, body = await doors.call("POST", "/agi/lasUpp", query={"arbetsgivare": REDOVISARE, "period": "202606"})
    assert (status, body) == (200, {"data": {"tillstand": "UNLOCKED"}})
    assert await doors.state("agi_submission_202606") is None
