"""Port of src/extensions/general/skatteverket/__tests__/vat-refusal.test.ts (crm#1866). The bodies are the shapes Skatteverket's API
description gives (momsdeklaration 1.0.24), plus the ones it does not."""

import json
from typing import Any

import httpx
import pytest
from api.common.js_json import js_stringify
from api.skatteverket.vat_refusal import describe_kontroll_errors, read_vat_refusal

E_SERVICE = "Går det fortfarande inte kan deklarationen lämnas direkt i Skatteverkets e-tjänst."
RETRY = f"Försök igen om en stund. {E_SERVICE}"


def refused(status: int, body: Any) -> httpx.Response:
  return httpx.Response(status, text=body if isinstance(body, str) else js_stringify(body))


def envelope(kod: int, user: str | None = None, developer: str | None = None) -> httpx.Response:
  return refused(kod, {"kod": kod, "meddelandeTillAnvandare": user, "meddelandeTillUtvecklare": developer})


def sentences(*said: str) -> str:
  return " ".join(said)


class TestSkatteverketsOwnEnvelope:
  def test_says_plainly_that_skatteverket_gave_no_reason_when_both_messages_are_null(self) -> None:
    refusal = read_vat_refusal(envelope(400), "draft")
    assert refusal.status == 400
    assert refusal.message == f"Skatteverket tog inte emot utkastet och angav ingen orsak (svarskod 400). {RETRY}"
    assert refusal.details == {"skv_step": "draft", "skv_status": 400, "skv_kod": 400}

  def test_gives_both_messages_verbatim_and_in_fields(self) -> None:
    refusal = read_vat_refusal(envelope(400, "Felaktig formatering av uppgift", "Felaktig formatering av periodintervall"), "draft")
    assert refusal.message == (
      f"Skatteverket tog inte emot utkastet: Felaktig formatering av uppgift. Skatteverkets detalj: Felaktig formatering av periodintervall. {RETRY}"
    )
    assert refusal.details == {
      "skv_step": "draft",
      "skv_status": 400,
      "skv_kod": 400,
      "skv_user_message": "Felaktig formatering av uppgift",
      "skv_developer_message": "Felaktig formatering av periodintervall",
    }

  def test_does_not_repeat_a_developer_message_that_says_the_same(self) -> None:
    refusal = read_vat_refusal(envelope(409, "Utkastet är låst", "Utkastet är låst"), "draft")
    assert refusal.message.count("Utkastet är låst") == 1

  def test_uses_the_developer_message_when_it_is_the_only_one(self) -> None:
    refusal = read_vat_refusal(envelope(400, None, "Felaktig formatering av periodintervall"), "validate")
    assert refusal.message.startswith("Skatteverket tog inte emot deklarationen för kontroll: Felaktig formatering av periodintervall. ")

  def test_masks_a_personnummer_in_the_sentence_and_the_fields(self) -> None:
    """An enskild firma's redovisare is the owner's own; this is the well-known made-up number."""
    refusal = read_vat_refusal(envelope(404, "Angiven redovisare [191212121212] kunde inte hittas", "Angiven redovisare kunde inte hittas"), "draft")
    assert "191212121212" not in refusal.message + json.dumps(refusal.details)
    assert refusal.details["skv_user_message"] == "Angiven redovisare [19121212-XXXX] kunde inte hittas"


class TestTheNextStepFollowsTheStatus:
  def test_a_missing_period_points_at_the_organisation_number_and_the_momsperiod(self) -> None:
    refusal = read_vat_refusal(envelope(404, "Period saknas", "Ingen redovisningsperiod för [202601] kunde hittas"), "draft")
    assert refusal.message == sentences(
      "Skatteverket tog inte emot utkastet: Period saknas.",
      "Skatteverkets detalj: Ingen redovisningsperiod för [202601] kunde hittas.",
      "Kontrollera att företagets organisationsnummer och momsperiod (månad, kvartal eller år) stämmer med det Skatteverket har registrerat.",
    )

  def test_a_locked_draft_says_to_sign_it_or_unlock_it(self) -> None:
    user = "Begäran kan ej utföras. Angivet utkast för period [202304] är låst"
    refusal = read_vat_refusal(envelope(409, user, "Begäran kan ej utföras. Utkastet är låst"), "draft")
    assert "Angivet utkast för period [202304] är låst." in refusal.message
    assert refusal.message.endswith("Signera det där, eller lås upp det under Fler åtgärder på momsdeklarationen och skicka igen.")

  @pytest.mark.parametrize("status", [500, 502, 503, 504])
  def test_a_technical_error_at_skatteverket_says_so_and_to_try_again(self, status: int) -> None:
    refusal = read_vat_refusal(envelope(status, "Tekniskt fel", "Service unavailable"), "lock")
    assert refusal.message == sentences(
      "Skatteverket låste inte utkastet för signering: Tekniskt fel. Skatteverkets detalj: Service unavailable.",
      "Skatteverkets tjänst har ett tekniskt fel just nu. Försök igen om en stund.",
    )

  def test_a_step_that_files_nothing_is_not_told_where_else_to_file(self) -> None:
    refusal = read_vat_refusal(refused(400, {"kod": 400, "meddelandeTillAnvandare": None}), "unlock")
    assert refusal.message == "Skatteverket låste inte upp utkastet och angav ingen orsak (svarskod 400). Försök igen om en stund."


class TestTheGatewaysAnswerAndTheBoxesItNames:
  def test_quotes_the_gateway_message_and_names_the_box_of_the_field_it_refuses(self) -> None:
    said = "/momsuppgift/momsForsaljningUtgaendeHog expected type: Number, found: String"
    refusal = read_vat_refusal(refused(400, {"message": said}), "draft")
    assert refusal.message == (f'Skatteverket tog inte emot utkastet. Skatteverkets svar: "{said}". Det gäller ruta 10 (Utgående moms 25%). {RETRY}')
    assert refusal.details == {
      "skv_step": "draft",
      "skv_status": 400,
      "skv_gateway_message": said,
      "skv_rutor": [{"ruta": "10", "label": "Utgående moms 25%"}],
    }

  def test_names_several_boxes_in_box_order(self) -> None:
    refusal = read_vat_refusal(refused(400, {"message": "/summaMoms is required; /ingaendeMomsAvdrag expected minimum: 0"}), "validate")
    assert "Det gäller ruta 48 (Ingående moms att dra av) och ruta 49 (Moms att betala eller få tillbaka)." in refusal.message

  def test_reads_the_one_word_field_import_as_a_path_never_as_a_word_of_the_sentence(self) -> None:
    as_path = read_vat_refusal(refused(400, {"message": "/momsuppgift/import expected type: Number"}), "draft")
    as_word = read_vat_refusal(refused(400, {"message": "Could not import the request body"}), "draft")
    assert as_path.details["skv_rutor"] == [{"ruta": "50", "label": "Beskattningsunderlag vid import"}]
    assert "skv_rutor" not in as_word.details

  def test_names_the_box_when_skatteverket_points_at_it_by_number(self) -> None:
    refusal = read_vat_refusal(envelope(400, "Det måste finnas ett belopp i fält 49."), "draft")
    said = "Det måste finnas ett belopp i fält 49. Det gäller ruta 49 (Moms att betala eller få tillbaka)."
    assert f"Skatteverket tog inte emot utkastet: {said}" in refusal.message

  def test_reads_the_quota_answer_the_gateway_gives_under_error(self) -> None:
    refusal = read_vat_refusal(refused(400, {"error": "Quota has been exceeded"}), "validate")
    assert 'Skatteverkets svar: "Quota has been exceeded".' in refusal.message
    assert refusal.details["skv_gateway_message"] == "Quota has been exceeded"


class TestABodyTheApiDescriptionDoesNotGive:
  def test_quotes_a_field_it_has_no_name_for_and_keeps_the_body_in_the_fields(self) -> None:
    body = {"kod": 400, "meddelandeTillAnvandare": None, "fel": [{"falt": "summaMoms", "text": "Beloppet saknas"}]}
    refusal = read_vat_refusal(refused(400, body), "draft")
    assert f'Skatteverkets svar: "{js_stringify(body)}".' in refusal.message
    assert "Det gäller ruta 49 (Moms att betala eller få tillbaka)." in refusal.message
    assert "angav ingen orsak" not in refusal.message
    assert refusal.details["skv_body"] == js_stringify(body)

  def test_quotes_a_short_plain_text_body(self) -> None:
    refusal = read_vat_refusal(refused(400, "bad rutor"), "draft")
    assert 'Skatteverkets svar: "bad rutor".' in refusal.message
    assert refusal.details["skv_body"] == "bad rutor"

  def test_never_prints_an_error_page_it_stays_in_the_fields_cut(self) -> None:
    page = f"<!DOCTYPE html><html><head><title>502</title></head><body>{'x' * 2000}</body></html>"
    refusal = read_vat_refusal(refused(502, page), "draft")
    assert refusal.message == (
      "Skatteverket tog inte emot utkastet och angav ingen orsak (svarskod 502). Skatteverkets tjänst har ett tekniskt fel just nu. Försök igen om en stund."
    )
    assert len(refusal.details["skv_body"]) == 501
    assert refusal.details["skv_body"].startswith("<!DOCTYPE html>")

  def test_reads_an_empty_body_as_no_reason_given(self) -> None:
    refusal = read_vat_refusal(refused(400, ""), "lock")
    assert refusal.message.startswith("Skatteverket låste inte utkastet för signering och angav ingen orsak (svarskod 400).")
    assert refusal.details == {"skv_step": "lock", "skv_status": 400}


class TestTheFindingsOfTheStepBefore:
  FINDINGS = {
    "status": "ERROR",
    "resultat": [
      {"kod": "49", "status": "ERROR", "beskrivning": "Det måste finnas ett belopp i fält 49."},
      {"kod": "FK004", "status": "ERROR", "beskrivning": "Belopp saknas för momspliktiga inköp"},
      {"kod": "10", "status": "WARNING", "beskrivning": "Ovanligt belopp"},
    ],
  }

  def test_names_the_saved_drafts_errors_when_the_lock_is_refused_without_a_reason(self) -> None:
    refusal = read_vat_refusal(refused(400, {"kod": 400, "meddelandeTillAnvandare": None}), "lock", kontrollresultat=self.FINDINGS)
    assert refusal.message == sentences(
      "Skatteverket låste inte utkastet för signering.",
      "Skatteverkets kontroll visade 2 fel: ruta 49 (Moms att betala eller få tillbaka): Det måste finnas ett belopp i fält 49;",
      f"FK004: Belopp saknas för momspliktiga inköp. {RETRY}",
    )

  def test_prefers_the_findings_the_refused_answer_carries_itself(self) -> None:
    own = {"status": "ERROR", "resultat": [{"kod": "05", "status": "ERROR", "beskrivning": "Beloppet är negativt"}]}
    refusal = read_vat_refusal(refused(400, {"kod": 400, "kontrollResultat": own}), "draft", kontrollresultat=self.FINDINGS)
    assert "Skatteverkets kontroll visade 1 fel: ruta 05 (Momspliktig försäljning): Beloppet är negativt." in refusal.message
    assert "FK004" not in refusal.message
    assert "skv_body" not in refusal.details


class TestDescribeKontrollErrors:
  @pytest.mark.parametrize(
    "kontroll", [None, {"status": "OK", "resultat": []}, {"resultat": [{"kod": "10", "status": "WARNING", "beskrivning": "Ovanligt belopp"}]}]
  )
  def test_is_none_without_error_findings(self, kontroll: Any) -> None:
    assert describe_kontroll_errors(kontroll) is None

  def test_spells_out_five_findings_and_counts_the_rest(self) -> None:
    resultat = [{"kod": f"K{i}", "status": "ERROR", "beskrivning": f"Fel {i}"} for i in range(7)]
    said = "Skatteverkets kontroll visade 7 fel: K0: Fel 0; K1: Fel 1; K2: Fel 2; K3: Fel 3; K4: Fel 4 (och 2 till)."
    assert describe_kontroll_errors({"resultat": resultat}) == said
