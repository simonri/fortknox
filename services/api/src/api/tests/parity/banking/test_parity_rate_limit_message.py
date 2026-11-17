"""banking.api.03's early port of src/extensions/general/enable-banking/lib/rate-limit-message.ts against Accounted
(fixtures from docs/port/tools/parity/record_banking_rate_limit_message.py): the Swedish and English text of every 429
BANK_RATE_LIMITED (rateLimitMessages, Node's Intl in Europe/Stockholm, sv-SE and en-GB: every month, both DST switches,
Stockholm midnight, the year rollover) and retryAfterSeconds.
"""

from api.open_banking.rate_limit_message import rate_limit_messages, retry_after_seconds


def test_rate_limit_messages_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(rate_limit_messages, parity_fixture("banking/rate_limit_messages.expected.json.gz"))


def test_retry_after_seconds_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(retry_after_seconds, parity_fixture("banking/retry_after_seconds.expected.json.gz"))
