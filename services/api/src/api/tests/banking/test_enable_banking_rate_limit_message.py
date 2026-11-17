"""Port of src/extensions/general/enable-banking/lib/__tests__/rate-limit-message.test.ts (3 cases), ported early by
banking.api.03 with its subject (api.open_banking.rate_limit_message). The full Intl surface is pinned by
tests/parity/banking/test_parity_rate_limit_message.py."""

from datetime import UTC, datetime

from api.open_banking.rate_limit_message import rate_limit_messages, retry_after_seconds

NOW = datetime(2026, 9, 20, 10, 0, tzinfo=UTC).timestamp() * 1000  # 12:00 in Stockholm


class TestRateLimitMessages:
  def test_names_the_stockholm_clock_time_as_at_the_earliest_and_says_no_renewal_is_needed(self) -> None:
    messages = rate_limit_messages(NOW + 60 * 60_000, NOW)
    assert messages["sv"] == ("Banken begränsar just nu hur ofta vi får hämta transaktioner. Försök igen tidigast 13:00. Anslutningen behöver inte förnyas.")
    assert "Try again at 13:00 (Swedish time) at the earliest." in messages["en"]

  def test_adds_the_day_when_the_cooldown_ends_on_another_stockholm_day(self) -> None:
    assert "Försök igen tidigast 21 sep. 08:00." in rate_limit_messages(NOW + 20 * 60 * 60_000, NOW)["sv"]


class TestRetryAfterSeconds:
  def test_rounds_up_and_never_answers_below_one_second(self) -> None:
    assert retry_after_seconds(NOW + 1500, NOW) == 2
    assert retry_after_seconds(NOW - 5000, NOW) == 1
