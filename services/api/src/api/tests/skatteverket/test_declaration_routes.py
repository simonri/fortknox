"""Ports of src/extensions/general/skatteverket/__tests__/declaration-completeness-gate.test.ts, declaration-lock-audit.test.ts,
declaration-signing-route.test.ts, declaration-view-routes.test.ts and payload-logging.test.ts' declaration cases, plus the draft
routes the TS left untested. The TS mocked skvRequest: here the calls reach the transport and the audit rows are the real ones."""

import json
from datetime import date
from typing import Any

import pytest
import pytest_asyncio
from api.common.structured_errors import get_error_entry
from api.skatteverket.submission_state import awaiting_signature_of
from api.tests.skatteverket.doors import INCOMPLETE, REDOVISARE, Doors, no_answers, open_doors, rutor
from api.tests.skatteverket.world import World, answer
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

BODY = {"periodType": "monthly", "year": 2026, "period": 6}
TARGET = {"redovisare": REDOVISARE, "redovisningsperiod": "202606"}
SIGNING_URL = "https://www7.skatteverket.se/portal/skriv-under"
SENDING = pytest.mark.parametrize("path", ["/declaration/draft", "/declaration/submit"])
LOGGING = pytest.mark.parametrize("path", ["/declaration/validate", "/declaration/draft"])
VIEWS = pytest.mark.parametrize(("path", "view"), [("/declaration/submitted", "inlamnat"), ("/declaration/decided", "beslutat")])


@SENDING
class TestCompletenessGate:
  async def test_refuses_an_incomplete_declaration_and_calls_skatteverket_zero_times(self, doors: Doors, path: str) -> None:
    doors.reports.rutor = INCOMPLETE
    status, body = await doors.call("POST", path, BODY)
    assert status == 422
    assert (body["code"], body["stage"]) == ("VAT_DECLARATION_INCOMPLETE", "completeness")
    assert "ofullständig" in body["error"]
    assert [(c["code"], c["status"]) for c in body["completeness_checks"]] == [("RC_BASIS_MISSING", "ERROR")]
    assert doors.skv.calls == []
    assert await doors.state("submission_202606") is None

  async def test_lets_a_complete_declaration_through(self, doors: Doors, path: str) -> None:
    doors.skv.on("/", answer({"kontrollResultat": {"resultat": []}, "signeringsLank": "https://skv.test/sign"}))
    status, _ = await doors.call("POST", path, BODY)
    assert status == 200
    sent = doors.skv.to("/utkast/")[0]
    assert sent.path.endswith(f"/utkast/{REDOVISARE}/202606")
    assert json.loads(sent.body or "") == {"momspliktigForsaljning": 600, "momsForsaljningUtgaendeHog": 150, "summaMoms": 150}

  async def test_answers_what_skatteverket_said_as_a_sentence_and_in_fields(self, doors: Doors, path: str) -> None:
    doors.skv.on("/", answer({"kod": 400, "meddelandeTillAnvandare": None, "meddelandeTillUtvecklare": None}, 400))
    status, body = await doors.call("POST", path, BODY)
    assert status == 400
    assert body["error"].startswith("Skatteverket tog inte emot ")
    assert " och angav ingen orsak (svarskod 400). Försök igen om en stund." in body["error"]
    assert "{" not in body["error"]
    assert (body["skv"]["skv_status"], body["skv"]["skv_kod"]) == (400, 400)

  async def test_scans_the_rakenskapsar_the_request_names(self, doors: Doors, path: str) -> None:
    doors.reports.rutor = INCOMPLETE
    doors.reports.year_end = "2026-03-31"
    await doors.call("POST", path, {**BODY, "periodType": "yearly", "period": 1, "fiscalPeriodId": "fp-1"})
    assert doors.reports.verdicts == ["fp-1"]


class TestSubmit:
  async def test_stops_at_skatteverkets_own_validation_errors_before_anything_is_saved(self, doors: Doors) -> None:
    findings = {"status": "ERROR", "resultat": [{"kod": "49", "status": "ERROR", "beskrivning": "Fel summa"}]}
    doors.skv.on("/kontrollera/", answer({"kontrollResultat": findings}))
    status, body = await doors.call("POST", "/declaration/submit", BODY)
    assert status == 422
    assert body == {
      "error": "Skatteverket hittade 1 valideringsfel i deklarationen.",
      "stage": "validation",
      "draft_saved": False,
      "kontrollResultat": findings,
    }
    assert await doors.endpoints() == [("declaration/validate", "ok")]

  async def test_a_refused_lock_leaves_the_saved_draft_and_says_so(self, doors: Doors) -> None:
    doors.skv.on("/", answer({"kontrollResultat": {"resultat": []}}))
    doors.skv.on("/las/", answer("", 500))
    status, body = await doors.call("POST", "/declaration/submit", BODY)
    assert (status, body["stage"], body["draft_saved"]) == (500, "lock", True)
    assert body["error"].startswith("Utkastet är sparat hos Skatteverket. ")
    state = await doors.state("submission_202606")
    assert (state["status"], state["periodType"], state["year"], state["period"]) == ("draft_saved", "monthly", 2026, 6)

  async def test_answers_the_signing_link_and_stores_the_locked_state(self, doors: Doors) -> None:
    doors.skv.on("/", answer({"kontrollResultat": {"resultat": []}, "signeringsLank": SIGNING_URL}))
    status, body = await doors.call("POST", "/declaration/submit", BODY)
    assert status == 200
    assert body["data"] == {
      "signeringsLank": SIGNING_URL,
      "redovisare": REDOVISARE,
      "redovisningsperiod": "202606",
      "kontrollResultat": {"resultat": []},
    }
    assert await doors.endpoints() == [("declaration/draft", "ok"), ("declaration/lock", "ok"), ("declaration/validate", "ok")]
    assert [call.path.split("/")[-3] for call in doors.skv.calls] == ["kontrollera", "utkast", "las"]
    assert (await doors.call("GET", "/declaration/signing", query=TARGET))[1]["data"]["signeringsLank"] == SIGNING_URL

  async def test_a_missing_field_is_a_400(self, doors: Doors) -> None:
    assert await doors.call("POST", "/declaration/submit", {"year": 2026}) == (400, {"error": "Saknar obligatoriska fält: periodType, year, period"})

  @pytest.mark.parametrize("change", [{"periodType": "weekly"}, {"period": 13}, {"year": "2026"}])
  async def test_a_period_that_is_none_never_becomes_a_url(self, doors: Doors, change: dict[str, Any]) -> None:
    status, body = await doors.call("POST", "/declaration/submit", {**BODY, **change})
    assert status == 500
    assert body == UNEXPECTED or body["error"].startswith("Ogiltig redovisningsperiod")
    assert doors.skv.calls == []

  async def test_a_yearly_declaration_files_under_the_month_its_year_ends(self, doors: Doors) -> None:
    doors.reports.year_end = "2026-03-31"
    doors.skv.on("/", answer({"signeringsLank": SIGNING_URL}))
    _, body = await doors.call("POST", "/declaration/submit", {"periodType": "yearly", "year": 2026, "period": 1})
    assert body["data"]["redovisningsperiod"] == "202603"


class TestLock:
  async def test_labels_the_lock_for_the_reset_guards_and_persists_the_signing_state(self, doors: Doors) -> None:
    doors.skv.on("/las/", answer({"signeringsLank": "https://skv.test/sign/vat"}))
    status, body = await doors.call("PUT", "/declaration/lock", query=TARGET)
    assert (status, body) == (200, {"data": {"signeringsLank": "https://skv.test/sign/vat"}})
    assert (doors.skv.calls[0].method, doors.skv.calls[0].path.split("/las/")[1]) == ("PUT", f"{REDOVISARE}/202606")
    [row] = await doors.world.audit(doors.company_id)
    assert (row["endpoint"], row["outcome"], row["ag_registered_id"], row["redovisningsperiod"]) == ("declaration/lock", "ok", REDOVISARE, "202606")
    assert (await doors.state("submission_202606"))["status"] == "draft_locked"

  async def test_does_not_persist_a_rejected_lock(self, doors: Doors) -> None:
    doors.skv.on("/las/", answer("already locked", 409))
    status, _ = await doors.call("PUT", "/declaration/lock", query=TARGET)
    assert status == 409
    assert await doors.endpoints() == [("declaration/lock", "skv_error")]
    assert await doors.state("submission_202606") is None

  async def test_unlocking_ends_the_wait_for_a_signature(self, doors: Doors) -> None:
    doors.skv.on("/las/", answer({"signeringsLank": SIGNING_URL}))
    await doors.call("PUT", "/declaration/lock", query=TARGET)
    doors.skv.on("/las/", answer("", 204))
    assert await doors.call("DELETE", "/declaration/lock", query=TARGET) == (200, {"success": True})
    assert await doors.call("GET", "/declaration/signing", query=TARGET) == (200, {"data": None})


class TestDraft:
  async def test_nothing_on_file_is_no_draft(self, doors: Doors) -> None:
    doors.skv.on("/utkast/", answer("", 404))
    assert await doors.call("GET", "/declaration/draft", query=TARGET) == (200, {"data": None})
    assert await doors.endpoints() == [("declaration/draft/read", "ok")]

  async def test_deleting_the_draft_clears_the_stored_state(self, doors: Doors) -> None:
    await doors.world.put_extension_value(doors.company_id, "submission_202606", {"status": "draft_saved"})
    doors.skv.on("/utkast/", answer("", 204))
    assert await doors.call("DELETE", "/declaration/draft", query=TARGET) == (200, {"success": True})
    assert await doors.state("submission_202606") is None

  async def test_without_a_period_nothing_is_asked(self, doors: Doors) -> None:
    assert await doors.call("GET", "/declaration/draft", query={"redovisare": REDOVISARE}) == (500, UNEXPECTED)
    assert doors.skv.calls == []


class TestSigningRoute:
  async def test_answers_the_signing_link_while_the_period_is_locked(self, doors: Doors) -> None:
    state = {"status": "draft_locked", "redovisningsperiod": "202608", "signeringsLank": SIGNING_URL, "updatedAt": "2026-10-26T13:43:59.000Z"}
    await doors.world.put_extension_value(doors.company_id, "submission_202608", json.dumps(state))
    assert await doors.call("GET", "/declaration/signing", query={"redovisningsperiod": "202608"}) == (
      200,
      {"data": {"signeringsLank": SIGNING_URL, "updatedAt": "2026-10-26T13:43:59.000Z"}},
    )

  async def test_answers_null_once_signed_or_when_nothing_is_stored(self, doors: Doors) -> None:
    query = {"redovisningsperiod": "202608"}
    assert await doors.call("GET", "/declaration/signing", query=query) == (200, {"data": None})
    await doors.world.put_extension_value(doors.company_id, "submission_202608", json.dumps({"status": "signed", "signeringsLank": SIGNING_URL}))
    assert await doors.call("GET", "/declaration/signing", query=query) == (200, {"data": None})

  async def test_a_period_that_is_not_yyyymm_is_a_400(self, doors: Doors) -> None:
    assert (await doors.call("GET", "/declaration/signing", query={"redovisningsperiod": "2026-08"}))[0] == 400


class TestAwaitingSignatureOf:
  async def test_reads_the_stored_string_and_the_object_alike(self) -> None:
    state = {"status": "draft_locked", "signeringsLank": SIGNING_URL}
    expected = {"signeringsLank": SIGNING_URL, "updatedAt": None}
    assert awaiting_signature_of(json.dumps(state)) == awaiting_signature_of(state) == expected

  async def test_never_hands_back_an_unsafe_link_a_saved_draft_or_unreadable_state(self) -> None:
    assert awaiting_signature_of({"status": "draft_locked", "signeringsLank": "javascript:alert(1)"}) is None
    assert awaiting_signature_of({"status": "draft_locked"}) is None
    assert awaiting_signature_of({"status": "draft_saved", "signeringsLank": SIGNING_URL}) is None
    assert awaiting_signature_of("{not json") is None


@VIEWS
class TestFiledViews:
  async def test_answers_the_filed_view(self, doors: Doors, path: str, view: str) -> None:
    doors.skv.on(f"/{view}/", answer({"ruta05": 1000}))
    assert await doors.call("GET", path, query=TARGET) == (200, {"data": {"ruta05": 1000}})
    assert doors.skv.calls[0].path.endswith(f"/{view}/{REDOVISARE}/202606")
    assert await doors.endpoints() == [(view, "ok")]

  async def test_answers_null_when_nothing_is_on_file(self, doors: Doors, path: str, view: str) -> None:
    doors.skv.on(f"/{view}/", answer("not found", 404))
    assert await doors.call("GET", path, query=TARGET) == (200, {"data": None})
    assert await doors.endpoints() == [(view, "ok")]

  async def test_a_url_naming_another_companys_number_is_refused_before_skatteverket_is_asked(self, doors: Doors, path: str, view: str) -> None:
    doors.world.system_auth("on")
    await doors.world.connection(doors.company_id, REDOVISARE)
    status, body = await doors.call("GET", path, query={**TARGET, "redovisare": "165599999999"})
    assert (status, body["error"]["code"]) == (403, "SKV_REDOVISARE_NOT_COMPANY")
    assert doors.skv.calls == []

  async def test_the_companys_own_number_in_any_form_reads_the_12_digit_one(self, doors: Doors, path: str, view: str) -> None:
    doors.skv.on(f"/{view}/", answer({}))
    for form in (REDOVISARE[2:], f"{REDOVISARE[2:8]}-{REDOVISARE[8:]}"):
      assert (await doors.call("GET", path, query={**TARGET, "redovisare": form}))[0] == 200
    assert {call.path.split(f"/{view}/")[1] for call in doors.skv.calls} == {f"{REDOVISARE}/202606"}

  async def test_never_forwards_skatteverkets_own_error_body(self, doors: Doors, path: str, view: str) -> None:
    doors.skv.on(f"/{view}/", answer("internal SKV stack trace", 500))
    assert await doors.call("GET", path, query=TARGET) == (502, {"error": "Skatteverket svarade med 500.", "code": "SKATTEVERKET_API_ERROR"})


class TestFiledViewsBeyondTheTs:
  @pytest.mark.parametrize(("path", "status"), [("/declaration/submitted", "submitted"), ("/declaration/decided", "confirmed")])
  async def test_a_filed_period_completes_its_moms_deadline(self, doors: Doors, path: str, status: str) -> None:
    deadline = await doors.world.insert(
      "deadlines",
      user_id=doors.world.user.id,
      company_id=doors.company_id,
      title="Moms juni",
      due_date=date(2026, 8, 12),
      deadline_type="tax",
      tax_deadline_type="moms_monthly",
      tax_period="2026-06",
    )
    doors.skv.on("/202606", answer({"kvittensnummer": "1"}))
    assert (await doors.call("GET", path, query={**TARGET, "periodType": "monthly", "year": "2026", "period": "6"}))[0] == 200
    row = (await doors.session.execute(text("SELECT status, is_completed FROM deadlines WHERE id = :id"), {"id": deadline})).one()
    assert tuple(row) == (status, True)

  async def test_without_a_connection_the_reader_is_asked_to_connect(self, doors: Doors) -> None:
    await doors.session.execute(text("DELETE FROM skatteverket_tokens WHERE company_id = :c"), {"c": doors.company_id})
    assert await doors.call("GET", "/declaration/submitted", query=TARGET) == (
      401,
      {"error": "Inte ansluten till Skatteverket.", "code": "NOT_CONNECTED"},
    )


PERSONNUMMER = "191212121212"
"""Skatteverket's public test personnummer. An enskild firma's redovisare is the owner's personnummer, so it may reach no log line."""

MARKER = 987654
"""A distinctive amount: in a log line, the momsuppgift leaked."""

UNEXPECTED = {"error": "Ett tekniskt fel uppstod i kontakten med Skatteverket. Försök igen om en stund."}


@pytest_asyncio.fixture
async def firm(world: World, monkeypatch: pytest.MonkeyPatch) -> Doors:
  doors = await open_doors(world, monkeypatch, org=PERSONNUMMER, entity_type="enskild_firma")
  doors.reports.rutor = rutor(ruta05=MARKER, ruta10=MARKER)
  return doors


def assert_nothing_personal(logged: str) -> None:
  assert PERSONNUMMER not in logged
  assert str(MARKER) not in logged


@LOGGING
class TestPayloadLogging:
  async def test_logs_nothing_personal_on_success(self, firm: Doors, path: str) -> None:
    firm.skv.on("/", answer({"kontrollresultat": {"resultat": []}}))
    assert (await firm.call("POST", path, BODY))[0] == 200
    assert PERSONNUMMER in firm.skv.calls[0].path
    assert_nothing_personal(firm.logged())

  async def test_logs_only_the_status_when_skatteverket_refuses(self, firm: Doors, path: str) -> None:
    firm.skv.on("/", answer(f"Felaktig redovisare {PERSONNUMMER}, belopp {MARKER}", 400))
    status, body = await firm.call("POST", path, BODY)
    assert status == 400
    assert [fields for _, fields in firm.log.calls["error"]] == [{"redovisningsperiod": "202606", "status": 400}]
    assert_nothing_personal(firm.logged())
    assert 'Skatteverkets svar: "Felaktig redovisare 19121212-XXXX' in body["error"]
    assert body["skv"]["skv_status"] == 400
    assert PERSONNUMMER not in json.dumps(body)

  async def test_an_unexpected_error_goes_through_the_redacting_logger(self, firm: Doors, path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_: Any, **__: Any) -> Any:
      raise RuntimeError(f"request to /kontrollera/{PERSONNUMMER}/202606 failed, belopp {MARKER}")

    monkeypatch.setattr("api.skatteverket.vat_submit.skv_request_with_auth", broken)
    assert await firm.call("POST", path, BODY) == (500, UNEXPECTED)
    logged = firm.logged()
    assert "API error" in logged
    assert_nothing_personal(logged)

  @pytest.mark.parametrize("platform", no_answers())
  async def test_no_answer_is_skatteverket_unavailable_and_not_our_error(self, firm: Doors, path: str, platform: Exception) -> None:
    firm.skv.on("/", platform)
    assert await firm.call("POST", path, BODY) == (
      503,
      {"error": "Skatteverket svarade inte i tid. Försök igen om en stund.", "code": "SKATTEVERKET_UNAVAILABLE"},
    )
    entry = get_error_entry("SKATTEVERKET_UNAVAILABLE")
    assert entry is not None
    assert entry.retryable is True
    assert "API error" not in firm.logged()


async def test_validate_keeps_a_thrown_sentence_written_for_the_person(doors: Doors, monkeypatch: pytest.MonkeyPatch) -> None:
  async def broken(*_: Any, **__: Any) -> Any:
    raise RuntimeError("Organisationsnummer saknas för företaget.")

  monkeypatch.setattr("api.skatteverket.vat_submit.skv_request_with_auth", broken)
  assert await doors.call("POST", "/declaration/validate", BODY) == (500, {"error": "Organisationsnummer saknas för företaget."})
