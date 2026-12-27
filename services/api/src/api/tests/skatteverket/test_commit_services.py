"""Port of src/extensions/general/skatteverket/__tests__/commit-services.test.ts: the services an approved MCP operation runs
(pending_operations' submit executors). The op-lifecycle translation is pending_operations' own test."""

import json
from typing import Any

import pytest
from api.salary.agi.generate_declaration import AgiDeclarationResult
from api.settings import settings
from api.tests.skatteverket.agi_run import SIGNING, AgiRun
from api.tests.skatteverket.doors import INCOMPLETE, REDOVISARE, Doors, no_answers
from api.tests.skatteverket.world import answer
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

VAT_PARAMS = {"period_type": "monthly", "year": 2025, "period": 3}
NO_ANSWER_RESULT = {
  "ok": False,
  "code": "SKATTEVERKET_UNAVAILABLE",
  "http_status": 503,
  "recoverable": True,
  "error": "Skatteverket svarade inte i tid. Försök igen om en stund.",
}


def verdict(result: dict[str, Any]) -> tuple[Any, ...]:
  return result["ok"], result["code"], result["http_status"], result["recoverable"]


async def commit_agi(agi: AgiRun) -> dict[str, Any]:
  result: dict[str, Any] = await agi.doors.service("commitSubmitAgi", {"salary_run_id": agi.run_id})
  return result


async def commit_vat(doors: Doors) -> dict[str, Any]:
  result: dict[str, Any] = await doors.service("commitSubmitVatDeclaration", VAT_PARAMS)
  return result


async def disconnect(doors: Doors) -> None:
  await doors.session.execute(text("DELETE FROM skatteverket_tokens WHERE company_id = :c"), {"c": doors.company_id})


class TestCommitSubmitAgi:
  async def test_regenerates_the_runs_underlag_before_posting_it_then_returns_the_signing_link(self, agi: AgiRun) -> None:
    agi.xml = "<Skatteverket>fresh</Skatteverket>"
    result = await commit_agi(agi)
    assert (result["ok"], result["signing_url"]) == (True, SIGNING["link"])
    assert agi.calls_at_generation == [0]
    assert agi.posted() == ["<Skatteverket>fresh</Skatteverket>"]

  async def test_says_the_underlag_was_regenerated_with_a_note_for_the_approver(self, agi: AgiRun) -> None:
    agi.xml = "<Skatteverket>fresh</Skatteverket>"
    result = await commit_agi(agi)
    assert result["underlag_regenerated"] is True
    assert "Mina sidor" in result["note"]

  async def test_says_nothing_of_a_regeneration_when_the_stored_xml_was_unchanged(self, agi: AgiRun) -> None:
    assert await commit_agi(agi) == {
      "ok": True,
      "signing_url": SIGNING["link"],
      "arbetsgivare": REDOVISARE,
      "period": "202606",
      "inlamning_id": 42,
      "tillstand": "LOCKED_FOR_SIGNING",
    }

  async def test_an_unexpected_failure_answers_a_sentence_never_the_thrown_text(self, agi: AgiRun, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_: Any, **__: Any) -> Any:
      raise RuntimeError("Failed to clear existing tokens: Edge Error 1104 Script not found | db-host.example.co")

    monkeypatch.setattr("api.skatteverket.agi_submit.agi_post_underlag", broken)
    assert await commit_agi(agi) == {
      "ok": False,
      "code": "SKATTEVERKET_INTERNAL_ERROR",
      "http_status": 500,
      "recoverable": False,
      "error": "Ett tekniskt fel uppstod i kontakten med Skatteverket. Försök igen om en stund.",
    }
    logged = agi.doors.logged()
    assert "commit service failed" in logged
    assert "Failed to clear existing tokens" in logged

  @pytest.mark.parametrize("platform", no_answers())
  async def test_no_answer_is_retryable_and_the_operation_is_kept(self, agi: AgiRun, platform: Exception) -> None:
    agi.doors.skv.on("/underlag", platform)
    assert await commit_agi(agi) == NO_ANSWER_RESULT

  async def test_no_answer_at_the_signing_link_keeps_the_operation_too(self, agi: AgiRun) -> None:
    agi.doors.skv.on("/skapaGranskningsunderlag", no_answers()[0].values[0])
    assert await commit_agi(agi) == NO_ANSWER_RESULT
    assert len(agi.posted()) == 1

  @pytest.mark.parametrize(("status", "body"), [(502, ""), (503, {"error": "Service Unavailable"}), (504, {"meddelandeTillAnvandare": "Tekniskt fel"})])
  async def test_a_gateway_answer_to_the_underlag_is_recoverable(self, agi: AgiRun, status: int, body: Any) -> None:
    agi.doors.skv.on("/underlag", answer(body, status))
    assert await commit_agi(agi) == {**NO_ANSWER_RESULT, "error": "Skatteverkets tjänst har ett tekniskt fel just nu. Försök igen om en stund."}

  async def test_a_503_to_the_kontrollresultat_keeps_the_operation(self, agi: AgiRun) -> None:
    agi.doors.skv.on("/kontrollresultat", answer("", 503))
    assert verdict(await commit_agi(agi)) == (False, "SKATTEVERKET_UNAVAILABLE", 503, True)
    assert agi.signing_calls() == []

  async def test_a_503_to_the_signing_link_keeps_the_operation(self, agi: AgiRun) -> None:
    agi.doors.skv.on("/skapaGranskningsunderlag", answer("", 503))
    assert verdict(await commit_agi(agi)) == (False, "SKATTEVERKET_UNAVAILABLE", 503, True)

  @pytest.mark.parametrize("status", [400, 500])
  async def test_a_refusal_in_skatteverkets_own_words_consumes_the_operation(self, agi: AgiRun, status: int) -> None:
    agi.doors.skv.on("/underlag", answer({"meddelandeTillAnvandare": "Skatteverket tog inte emot underlaget."}, status))
    result = await commit_agi(agi)
    assert verdict(result) == (False, "SKATTEVERKET_SUBMIT_REJECTED", status, False)
    assert result["error"] == "Skatteverket tog inte emot underlaget."

  async def test_a_503_of_our_own_is_not_read_as_service_down(self, agi: AgiRun) -> None:
    agi.refusal = AgiDeclarationResult(ok=False, code="AGI_GENERATION_FAILED", status=503, details={"message": "AGI-underlaget kunde inte skapas."})
    result = await commit_agi(agi)
    assert verdict(result) == (False, "AGI_GENERATION_FAILED", 503, False)
    assert result["error"] == "AGI-underlaget kunde inte skapas."
    assert agi.posted() == []

  async def test_a_lost_connection_stays_recoverable(self, agi: AgiRun) -> None:
    await disconnect(agi.doors)
    result = await commit_agi(agi)
    assert (result["ok"], result["code"], result["recoverable"]) == (False, "SKATTEVERKET_NOT_CONNECTED", True)
    assert "Skatteverket" in result["error"]

  async def test_a_refused_regeneration_is_non_recoverable_and_posts_nothing(self, agi: AgiRun) -> None:
    agi.refusal = AgiDeclarationResult(ok=False, code="AGI_INCOMPLETE_DATA", status=400, details={"message": "AGI kräver telefon."})
    result = await commit_agi(agi)
    assert verdict(result) == (False, "AGI_INCOMPLETE_DATA", 400, False)
    assert result["error"] == "AGI kräver telefon."
    assert agi.posted() == []


class TestCommitSubmitVatDeclaration:
  async def test_flag_off_is_a_recoverable_extension_disabled(self, doors: Doors, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SKATTEVERKET_ENABLED", False)
    result = await commit_vat(doors)
    assert (result["ok"], result["code"], result["recoverable"]) == (False, "EXTENSION_DISABLED", True)
    assert doors.skv.calls == []

  async def test_posts_the_utkast_then_locks_it_and_answers_the_signing_url(self, doors: Doors) -> None:
    doors.skv.on("/utkast/", answer({"kontrollResultat": {"status": "OK"}}))
    doors.skv.on("/las/", answer({"signeringsLank": "https://skv.test/sign/abc"}))
    result = await commit_vat(doors)
    assert (result["ok"], result["signing_url"]) == (True, "https://skv.test/sign/abc")
    assert [(call.method, "/".join(call.path.split("/")[-3:])) for call in doors.skv.calls] == [
      ("POST", f"utkast/{REDOVISARE}/202503"),
      ("PUT", f"las/{REDOVISARE}/202503"),
    ]

  async def test_params_without_a_period_answer_a_result_and_file_nothing(self, doors: Doors) -> None:
    result = await doors.service("commitSubmitVatDeclaration", {"year": 2025})
    assert verdict(result) == (False, "SKATTEVERKET_INTERNAL_ERROR", 500, False)
    assert doors.skv.calls == []

  async def test_a_rejected_utkast_is_non_recoverable_and_never_locked(self, doors: Doors) -> None:
    doors.skv.on("/utkast/", answer("bad rutor", 400))
    result = await commit_vat(doors)
    assert (result["ok"], result["http_status"], result["recoverable"]) == (False, 400, False)
    assert len(doors.skv.calls) == 1

  async def test_a_refusal_without_a_reason_says_so_and_carries_the_status_and_kod(self, doors: Doors) -> None:
    doors.skv.on("/utkast/", answer({"kod": 400, "meddelandeTillAnvandare": None, "meddelandeTillUtvecklare": None}, 400))
    assert await commit_vat(doors) == {
      "ok": False,
      "code": "SKATTEVERKET_SUBMIT_REJECTED",
      "http_status": 400,
      "recoverable": False,
      "error": "Skatteverket tog inte emot utkastet och angav ingen orsak (svarskod 400). Försök igen om en stund. "
      + "Går det fortfarande inte kan deklarationen lämnas direkt i Skatteverkets e-tjänst.",
      "details": {"stage": "draft", "draft_saved": False, "skv_step": "draft", "skv_status": 400, "skv_kod": 400},
    }

  async def test_a_refused_las_carries_the_saved_draft_and_its_kontrollresultat(self, doors: Doors) -> None:
    kontroll = {"status": "OK", "resultat": []}
    doors.skv.on("/utkast/", answer({"kontrollResultat": kontroll}))
    refusal = {"kod": 409, "meddelandeTillAnvandare": "Begäran kan ej utföras", "meddelandeTillUtvecklare": None}
    doors.skv.on("/las/", answer(refusal, 409))
    result = await commit_vat(doors)
    assert verdict(result) == (False, "SKATTEVERKET_SUBMIT_REJECTED", 409, False)
    assert result["details"] == {
      "stage": "lock",
      "draft_saved": True,
      "skv_step": "lock",
      "skv_status": 409,
      "skv_kod": 409,
      "skv_user_message": "Begäran kan ej utföras",
      "kontrollresultat": kontroll,
    }
    assert result["error"].startswith("Utkastet är sparat hos Skatteverket. Skatteverket låste inte utkastet för signering: Begäran kan ej utföras.")

  @pytest.mark.parametrize("status", [502, 503, 504])
  async def test_a_gateway_answer_is_recoverable(self, doors: Doors, status: int) -> None:
    body = {"kod": status, "meddelandeTillAnvandare": "Tekniskt fel", "meddelandeTillUtvecklare": "Service unavailable"}
    doors.skv.on("/utkast/", answer(body, status))
    result = await commit_vat(doors)
    assert verdict(result) == (False, "SKATTEVERKET_UNAVAILABLE", 503, True)
    assert result["error"] == (
      "Skatteverket tog inte emot utkastet: Tekniskt fel. Skatteverkets detalj: Service unavailable. "
      + "Skatteverkets tjänst har ett tekniskt fel just nu. Försök igen om en stund."
    )

  async def test_a_500_from_skatteverket_is_still_a_refusal(self, doors: Doors) -> None:
    body = {"kod": 500, "meddelandeTillAnvandare": "Tekniskt fel", "meddelandeTillUtvecklare": "Internal server error"}
    doors.skv.on("/utkast/", answer(body, 500))
    assert verdict(await commit_vat(doors)) == (False, "SKATTEVERKET_SUBMIT_REJECTED", 500, False)

  async def test_a_lock_without_a_signing_link_is_our_own_502_and_consumes_the_operation(self, doors: Doors) -> None:
    doors.skv.on("/", answer({}))
    assert verdict(await commit_vat(doors)) == (False, "SKATTEVERKET_SUBMIT_REJECTED", 502, False)

  @pytest.mark.parametrize("platform", no_answers())
  async def test_no_answer_is_retryable_and_the_operation_is_kept(self, doors: Doors, platform: Exception) -> None:
    doors.skv.on("/", platform)
    assert await commit_vat(doors) == NO_ANSWER_RESULT

  async def test_books_now_incomplete_refuse_with_the_findings_and_zero_calls(self, doors: Doors) -> None:
    doors.reports.rutor = INCOMPLETE
    result = await commit_vat(doors)
    assert verdict(result) == (False, "VAT_DECLARATION_INCOMPLETE", 422, False)
    assert "ofullständig" in result["error"]
    assert [(c["code"], c["status"]) for c in result["details"]["completeness_checks"]] == [("RC_BASIS_MISSING", "ERROR")]
    assert doors.skv.calls == []

  async def test_a_lost_connection_is_recoverable(self, doors: Doors) -> None:
    await disconnect(doors)
    result = await commit_vat(doors)
    assert (result["ok"], result["code"], result["recoverable"]) == (False, "SKATTEVERKET_NOT_CONNECTED", True)

  async def test_the_result_is_json_the_stored_operation_can_hold(self, doors: Doors) -> None:
    doors.skv.on("/", answer({"signeringsLank": "https://skv.test/sign"}))
    assert json.loads(json.dumps(await commit_vat(doors)))["ok"] is True
