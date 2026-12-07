"""Port of src/lib/errors/__tests__/get-bank-connection-error-message.test.ts: the PSD2 callback mapper (issue #1716).
Raw provider tokens used to reach the user verbatim ("server_error", "invalid_state"), which left them with nothing
to act on and support with nothing to answer."""

from api.common.error_messages import classify_bank_connection_denial, get_bank_connection_error_message
from api.tests.platform.errors_at_pin import at_pin


class TestGetBankConnectionErrorMessage:
  def test_maps_a_user_cancel_without_echoing_the_provider_text(self) -> None:
    msg = get_bank_connection_error_message("access_denied", "User cancelled")
    assert "Anslutningen avbröts hos banken" in msg
    assert "User cancelled" not in msg

  def test_treats_a_bare_access_denied_as_a_cancel(self) -> None:
    assert "Anslutningen avbröts hos banken" in get_bank_connection_error_message("access_denied")

  def test_treats_a_declined_consent_as_a_cancel_not_a_bank_side_refusal(self) -> None:
    msg = get_bank_connection_error_message("access_denied", "Denied data sharing consent")
    assert "Anslutningen avbröts hos banken" in msg
    assert "Denied data sharing consent" not in msg

  def test_explains_a_refused_login_as_a_fullmakt_problem_not_a_cancel(self) -> None:
    # Handelsbanken reports an unlinked "API Företag" fullmakt this way; it used to read as "you cancelled".
    msg = get_bank_connection_error_message("access_denied", "Invalid credentials")
    assert "godkände inte inloggningen" in msg
    assert "fullmakt" in msg
    assert "Anslutningen avbröts" not in msg
    assert "(Invalid credentials)" in msg

  def test_explains_a_closed_account_information_door_as_something_the_bank_must_enable(self) -> None:
    msg = get_bank_connection_error_message("access_denied", "You cannot retrieve account information, please ask PSU to contact bank")
    assert "tillgång till kontoinformation" in msg
    assert "Be banken" in msg
    assert "Anslutningen avbröts" not in msg
    assert "(You cannot retrieve account information" in msg

  def test_falls_back_to_the_generic_rejection_with_the_bank_text_for_an_unknown_access_denied_description(self) -> None:
    msg = get_bank_connection_error_message("access_denied", "ASPSP internal policy 42")
    assert "Banken avvisade anslutningen" in msg
    assert "(ASPSP internal policy 42)" in msg
    assert "Anslutningen avbröts" not in msg

  def test_treats_cancelled_by_user_descriptions_as_a_cancel_regardless_of_code(self) -> None:
    assert "Anslutningen avbröts hos banken" in get_bank_connection_error_message("server_error", "Cancelled by user")

  def test_maps_a_bare_server_error_to_the_bank_side_failure_explanation(self) -> None:
    msg = get_bank_connection_error_message("server_error")
    assert "fel på bankens sida" in msg
    assert "fullmakt" in msg

  def test_surfaces_the_provider_description_in_parentheses_on_unknown_codes(self) -> None:
    msg = get_bank_connection_error_message("aspsp_error", "PSU lacks corporate mandate")
    assert "Banken avvisade anslutningen" in msg
    assert "(PSU lacks corporate mandate)" in msg

  def test_does_not_duplicate_the_code_when_the_description_equals_the_code(self) -> None:
    msg = get_bank_connection_error_message("server_error", "server_error")
    assert "fel på bankens sida" in msg
    assert "(server_error)" not in msg

  def test_maps_session_expiry_descriptions_to_the_expired_session_message(self) -> None:
    msg = get_bank_connection_error_message("server_error", "Session expired at ASPSP")
    assert "inloggningssession" in msg
    assert "(Session expired at ASPSP)" in msg

  def test_maps_the_internal_invalid_state_token_to_a_retry_explanation(self) -> None:
    msg = get_bank_connection_error_message("invalid_state")
    assert "Starta bankkopplingen på nytt" in msg
    assert "invalid_state" not in msg

  def test_maps_missing_parameters_and_invalid_code_format_to_swedish(self) -> None:
    assert "ofullständigt svar" in get_bank_connection_error_message("missing_parameters")
    assert "ogiltigt svar" in get_bank_connection_error_message("invalid_code_format")

  def test_maps_temporarily_unavailable_to_the_try_later_message(self) -> None:
    assert "tillfälligt otillgänglig" in get_bank_connection_error_message("temporarily_unavailable")

  def test_falls_back_to_a_swedish_rejection_message_for_unknown_codes_without_description(self) -> None:
    msg = get_bank_connection_error_message("weird_code")
    assert "Banken avvisade anslutningen" in msg
    assert "weird_code" not in msg


class TestClassifyBankConnectionDenial:
  def test_classifies_the_denial_shapes_the_settings_page_keys_its_hints_on(self) -> None:
    assert classify_bank_connection_denial("access_denied") == "cancelled"
    assert classify_bank_connection_denial("access_denied", "User cancelled") == "cancelled"
    assert classify_bank_connection_denial("access_denied", "Denied data sharing consent") == "cancelled"
    assert classify_bank_connection_denial("server_error", "Cancelled by user") == "cancelled"
    assert classify_bank_connection_denial("access_denied", "Invalid credentials") == "invalid_credentials"
    assert classify_bank_connection_denial("access_denied", "You cannot retrieve account information, please ask PSU to contact bank") == "account_access"
    assert classify_bank_connection_denial("access_denied", "ASPSP internal policy 42") == "other"

  @at_pin("a cancel named in the code itself")
  def test_reads_a_cancel_named_in_the_code_itself_with_no_description_as_a_cancel(self) -> None:
    assert classify_bank_connection_denial("cancelled") == "cancelled"
    assert "Anslutningen avbröts hos banken" in get_bank_connection_error_message("cancelled")

  def test_returns_none_for_every_non_denial_code(self) -> None:
    assert classify_bank_connection_denial("server_error") is None
    assert classify_bank_connection_denial("temporarily_unavailable", "try later") is None
    assert classify_bank_connection_denial("invalid_state") is None
