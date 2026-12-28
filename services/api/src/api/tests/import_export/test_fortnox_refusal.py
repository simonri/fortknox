"""Port of src/lib/providers/fortnox/__tests__/permission-error.test.ts: a Fortnox error's readable message, and the one
reading of a refusal. The bodies are live answers. isFortnoxPermissionError is `fortnox_refusal(error) is not None` at the
callers."""

import json

import pytest
from api.migration_providers.provider_errors import FortnoxApiError, FortnoxRefusal, fortnox_error_message, fortnox_refusal


def body(message: str, code: int | None = None) -> str:
  return json.dumps({"ErrorInformation": {"error": 1, "message": message, **({"code": code} if code else {})}}, ensure_ascii=False)


class TestFortnoxErrorMessage:
  def test_reads_the_message_of_a_fortnox_error_body(self) -> None:
    error = FortnoxApiError("Fortnox API error: 400 Bad Request", 400, body("Kan inte hitta kontot.", 2000423))
    assert fortnox_error_message(error) == "Kan inte hitta kontot."

  def test_falls_back_to_the_raw_body_and_to_none_when_there_is_none(self) -> None:
    assert fortnox_error_message(FortnoxApiError("x", 500, "Gateway timeout")) == "Gateway timeout"
    assert fortnox_error_message(FortnoxApiError("x", 500, "")) is None
    assert fortnox_error_message(Exception("not fortnox")) is None


class TestFortnoxRefusal:
  @pytest.mark.parametrize(
    ("status", "text"),
    [
      (403, body("Saknar behörighet för leverantörsregister.", 2003275)),
      (400, body("Saknar behörighet för leverantörsfaktura.", 2002182)),
      (400, body("Saknar behörighet för kundregister.", 2001538)),
      (400, body("Saknar rättighet för att använda verifikationer.", 2001381)),
      (400, body("Invalid scope")),
      pytest.param(403, "Du saknar behörighet för GET-anrop mot /3/invoices", id="plain text without a code"),
      pytest.param(403, None, id="no body"),
    ],
  )
  def test_reads_a_user_who_may_not_see_a_register_as_a_permission_refusal(self, status: int, text: str | None) -> None:
    assert fortnox_refusal(FortnoxApiError("x", status, text)) == FortnoxRefusal("permission", documented=False)

  @pytest.mark.parametrize(
    ("status", "message", "code", "reason"),
    [
      (400, "Det finns ingen aktiv licens för önskat scope.", 2001101, "license"),
      (403, "Har inte behörighet för scope.", 2000663, "permission"),
      (400, "Du saknar behörighet till denna resurs.", 2000663, "permission"),
      (400, "Api-licens saknas.", 2001103, "api_license"),
    ],
  )
  def test_names_the_documented_codes_as_documented_whatever_the_status(self, status: int, message: str, code: int, reason: str) -> None:
    refusal = fortnox_refusal(FortnoxApiError("x", status, body(message, code)))
    assert refusal is not None
    assert (refusal.reason, refusal.documented) == (reason, True)

  @pytest.mark.parametrize(("message", "reason"), [("Det finns ingen aktiv licens för önskat scope.", "license"), ("Api-licens saknas.", "api_license")])
  def test_tells_a_licence_from_a_right_by_the_sentence_without_a_documented_code(self, message: str, reason: str) -> None:
    refusal = fortnox_refusal(FortnoxApiError("x", 400, body(message)))
    assert refusal is not None
    assert (refusal.reason, refusal.documented) == (reason, False)

  @pytest.mark.parametrize(
    "error",
    [
      FortnoxApiError("x", 401),
      FortnoxApiError("x", 401, body("Ogiltig inloggning", 2000310)),
      FortnoxApiError("x", 400, ""),
      FortnoxApiError("x", 400, body("Kan inte hitta kontot.", 2000423)),
      FortnoxApiError("x", 404, body("Saknar behörighet för kundregister.")),
      # An outage or a rate limit is never a refusal, even with a refusal code in the body.
      FortnoxApiError("x", 503, body("Api-licens saknas.", 2001103)),
      FortnoxApiError("x", 429, body("Har inte behörighet för scope.", 2000663)),
      Exception("Saknar behörighet för kundregister."),
    ],
  )
  def test_is_none_for_what_is_not_a_refusal(self, error: Exception) -> None:
    assert fortnox_refusal(error) is None
