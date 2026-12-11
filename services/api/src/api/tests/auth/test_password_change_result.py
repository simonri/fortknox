"""Accounted's src/lib/auth/__tests__/password-change-result.test.ts against api.auth.password_change_result and the
registry entry it names (ported early by auth.delta.01)."""

from api.auth.password_change_result import PASSWORD_CHANGED_REVOCATION_UNCONFIRMED, password_saved_despite_failure
from api.common.structured_errors import get_error_entry


class TestPasswordSavedDespiteFailure:
  def test_is_true_for_the_failure_that_leaves_the_password_saved(self) -> None:
    body = {
      "error": {
        "code": PASSWORD_CHANGED_REVOCATION_UNCONFIRMED,
        "message": "Lösenordet är sparat, men ...",
        "details": {"passwordChanged": True, "otherSessionsEnded": False, "sessionKept": True},
      }
    }
    assert password_saved_despite_failure(body) is True

  def test_reads_the_flag_as_well_as_the_code(self) -> None:
    # Another failure after the write is not offered as a retry.
    assert password_saved_despite_failure({"error": {"code": "SOMETHING_ELSE", "details": {"passwordChanged": True}}}) is True
    assert password_saved_despite_failure({"error": {"code": PASSWORD_CHANGED_REVOCATION_UNCONFIRMED}}) is True

  def test_is_false_for_every_failure_where_the_password_was_not_written(self) -> None:
    # The route's own refusals: a string, the AAL2 step-up among them.
    assert password_saved_despite_failure({"error": "Något gick fel. Försök igen."}) is False
    assert password_saved_despite_failure({"error": "AAL2 session is required to update email or password when MFA is enabled"}) is False
    assert password_saved_despite_failure({"error": {"code": "VALIDATION_ERROR", "details": {"issues": []}}}) is False
    assert password_saved_despite_failure({"error": {"code": "INTERNAL_ERROR", "details": {"passwordChanged": False}}}) is False
    # A body that could not be parsed.
    assert password_saved_despite_failure({}) is False
    assert password_saved_despite_failure(None) is False
    assert password_saved_despite_failure("nope") is False


class TestRegistryEntry:
  def test_is_registered_as_a_server_error_that_is_never_retried_with_a_sentence_in_both_languages(self) -> None:
    entry = get_error_entry(PASSWORD_CHANGED_REVOCATION_UNCONFIRMED)
    assert entry is not None
    assert entry.http_status == 500
    assert entry.retryable is False
    # The password IS saved, the other devices are NOT confirmed signed out, and the way out is the global sign-out
    # by its name in the app.
    assert "Lösenordet är sparat" in entry.message_sv
    assert "Logga ut från alla enheter" in entry.message_sv
    assert "The password was saved" in entry.message_en
    assert "Sign out of all devices" in entry.message_en
