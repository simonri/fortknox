"""Port of src/extensions/general/skatteverket/__tests__/vat-submit.test.ts: the filing chain (kontrollera -> utkast -> lås) the
one-click route and the commit service share. The TS mocked skvRequest and buildMomsuppgift; here the calls reach the transport,
the figures are handed in as reports' declaration, and the state is read back from extension_data."""

import json
from typing import Any

import pytest
from api.reports import vat_declaration
from api.skatteverket.declaration_prep import VatPeriodInput
from api.skatteverket.vat_submit import submit_vat_declaration_chain
from api.tests.skatteverket.doors import INCOMPLETE, REDOVISARE, Doors
from api.tests.skatteverket.world import answer

pytestmark = pytest.mark.asyncio

JUNE = VatPeriodInput("monthly", 2026, 6)
STATE = "submission_202606"
NO_REASON = {"kod": 400, "meddelandeTillAnvandare": None, "meddelandeTillUtvecklare": None}


async def submit(doors: Doors, period: VatPeriodInput = JUNE, **options: Any) -> dict[str, Any]:
  return await submit_vat_declaration_chain(doors.context(), period, **options)


def steps(doors: Doors) -> list[str]:
  return ["/".join(call.path.split("/")[-3:]) for call in doors.skv.calls]


def stop(result: dict[str, Any]) -> tuple[Any, ...]:
  return result["ok"], result["stage"], result["httpStatus"], result["draftSaved"]


class TestCompletenessGate:
  @pytest.mark.parametrize("options", [{"validate": True}, {}], ids=["the one-click route (with kontrollera)", "the approval commit (no kontrollera)"])
  async def test_an_incomplete_declaration_stops_before_any_call_to_skatteverket(self, doors: Doors, options: dict[str, Any]) -> None:
    doors.reports.rutor = INCOMPLETE
    result = await submit(doors, **options)
    assert stop(result) == (False, "completeness", 422, False)
    assert result["kontrollresultat"] is None
    assert "ofullständig" in result["error"]
    assert [(c["code"], c["status"]) for c in result["completenessChecks"]] == [("RC_BASIS_MISSING", "ERROR")]
    assert doors.skv.calls == []
    assert await doors.state(STATE) is None

  async def test_scans_the_rakenskapsar_the_declaration_was_computed_for(self, doors: Doors, monkeypatch: pytest.MonkeyPatch) -> None:
    computed: list[tuple[Any, ...]] = []

    async def declaration(session: Any, company_id: Any, *period: Any, **options: Any) -> dict[str, Any]:
      computed.append((company_id, *period, options))
      return await doors.reports.declaration(session, company_id, *period, **options)

    monkeypatch.setattr(vat_declaration, "calculate_vat_declaration", declaration)
    doors.skv.on("/utkast/", answer({}))
    doors.skv.on("/las/", answer({"signeringsLank": "https://skv.test/s"}))
    await submit(doors, VatPeriodInput("monthly", 2026, 6, "fp-1"))
    assert computed == [(doors.company_id, "monthly", 2026, 6, {"fiscal_period_id": "fp-1"})]
    assert doors.reports.verdicts == ["fp-1"]


class TestSubmitVatDeclarationChain:
  async def test_validation_errors_abort_before_any_write_at_skatteverket(self, doors: Doors) -> None:
    findings = {"status": "ERROR", "resultat": [{"kod": "49", "status": "ERROR", "beskrivning": "Summan stämmer inte"}]}
    doors.skv.on("/kontrollera/", answer({"kontrollResultat": findings}))
    result = await submit(doors, validate=True)
    assert stop(result) == (False, "validation", 422, False)
    assert steps(doors) == [f"kontrollera/{REDOVISARE}/202606"]
    assert await doors.state(STATE) is None

  async def test_validation_warnings_do_not_block_the_chain(self, doors: Doors) -> None:
    findings = {"status": "WARNING", "resultat": [{"kod": "10", "status": "WARNING", "beskrivning": "Ovanligt belopp"}]}
    doors.skv.on("/kontrollera/", answer({"kontrollResultat": findings}))
    doors.skv.on("/utkast/", answer({"kontrollResultat": {"status": "OK"}}))
    doors.skv.on("/las/", answer({"signeringsLank": "https://skv.test/sign/abc"}))
    result = await submit(doors, validate=True)
    assert (result["ok"], result["signingUrl"]) == (True, "https://skv.test/sign/abc")
    assert len(doors.skv.calls) == 3
    state = await doors.state(STATE)
    # The picker's period, for the kvittens cron.
    assert (state["status"], state["periodType"], state["year"], state["period"]) == ("draft_locked", "monthly", 2026, 6)
    assert state["signeringsLank"] == "https://skv.test/sign/abc"

  async def test_skips_kontrollera_when_validate_is_not_requested(self, doors: Doors) -> None:
    doors.skv.on("/utkast/", answer({}))
    doors.skv.on("/las/", answer({"signeringsLank": "https://skv.test/sign/xyz"}))
    result = await submit(doors)
    assert (result["ok"], result["signingUrl"]) == (True, "https://skv.test/sign/xyz")
    assert steps(doors) == [f"utkast/{REDOVISARE}/202606", f"las/{REDOVISARE}/202606"]

  async def test_a_failed_utkast_is_stage_draft_with_nothing_saved(self, doors: Doors) -> None:
    doors.skv.on("/utkast/", answer("bad rutor", 400))
    assert stop(await submit(doors)) == (False, "draft", 400, False)
    assert len(doors.skv.calls) == 1
    assert await doors.state(STATE) is None

  async def test_a_failed_las_is_stage_lock_with_the_draft_saved(self, doors: Doors) -> None:
    doors.skv.on("/utkast/", answer({}))
    doors.skv.on("/las/", answer("redan låst", 409))
    assert stop(await submit(doors)) == (False, "lock", 409, True)
    assert (await doors.state(STATE))["status"] == "draft_saved"

  async def test_a_refused_utkast_says_what_skatteverket_answered_as_a_sentence_and_in_fields(self, doors: Doors) -> None:
    """crm#1866: an envelope with both messages null read as an empty error."""
    doors.skv.on("/utkast/", answer(NO_REASON, 400))
    result = await submit(doors)
    assert result["error"].startswith("Skatteverket tog inte emot utkastet och angav ingen orsak (svarskod 400). ")
    assert "meddelandeTillAnvandare" not in result["error"]
    assert result["skv"] == {"skv_step": "draft", "skv_status": 400, "skv_kod": 400}

  async def test_a_refused_kontrollera_is_read_the_same_way_before_anything_is_written(self, doors: Doors) -> None:
    refusal = {"kod": 404, "meddelandeTillAnvandare": "Period saknas", "meddelandeTillUtvecklare": "Ingen redovisningsperiod för [202606] kunde hittas"}
    doors.skv.on("/kontrollera/", answer(refusal, 404))
    result = await submit(doors, validate=True)
    assert stop(result) == (False, "validation", 404, False)
    assert "Skatteverket tog inte emot deklarationen för kontroll: Period saknas." in result["error"]
    skv = result["skv"]
    assert (skv["skv_step"], skv["skv_status"], skv["skv_user_message"]) == ("validate", 404, "Period saknas")
    assert len(doors.skv.calls) == 1

  async def test_a_refused_las_names_the_saved_draft_the_answer_and_the_drafts_own_findings(self, doors: Doors) -> None:
    findings = {"status": "ERROR", "resultat": [{"kod": "49", "status": "ERROR", "beskrivning": "Det måste finnas ett belopp i fält 49."}]}
    doors.skv.on("/utkast/", answer({"kontrollResultat": findings}))
    doors.skv.on("/las/", answer(NO_REASON, 400))
    result = await submit(doors)
    assert stop(result) == (False, "lock", 400, True)
    assert result["error"] == (
      "Utkastet är sparat hos Skatteverket. Skatteverket låste inte utkastet för signering. "
      + "Skatteverkets kontroll visade 1 fel: ruta 49 (Moms att betala eller få tillbaka): Det måste finnas ett belopp i fält 49. "
      + "Försök igen om en stund. Går det fortfarande inte kan deklarationen lämnas direkt i Skatteverkets e-tjänst."
    )
    assert result["skv"] == {"skv_step": "lock", "skv_status": 400, "skv_kod": 400}

  async def test_a_las_without_a_signing_link_is_stage_lock_502_with_the_draft_saved(self, doors: Doors) -> None:
    doors.skv.on("/", answer({}))
    assert stop(await submit(doors)) == (False, "lock", 502, True)
    assert json.loads(doors.skv.to("/utkast/")[0].body or "")["summaMoms"] == 150
