"""The typed failures of reading a bank through Accounted Connect (the error classes of src/lib/bank-feed/connect.ts,
ported early by banking.delta.07 for the sync that dispatches on them; the adapter itself comes with banking.api.10).
"""

BANK_FEED_CONSENT_OVER = "BANK_FEED_CONSENT_OVER"
"""The consent is over (expired, revoked, rejected, unknown): only a new consent helps."""
BANK_FEED_RATE_LIMITED = "BANK_FEED_RATE_LIMITED"
"""The daily read budget of the consent is spent (ours or the bank's)."""
BANK_FEED_THROTTLED = "BANK_FEED_THROTTLED"
"""The bank is busy for a moment (its short throttle): try again shortly."""
BANK_FEED_NOT_FOUND = "BANK_FEED_NOT_FOUND"
"""The bank does not know the consent, account or authorisation."""


class BankFeedError(Exception):
  """`status` is the HTTP status the service answered with (None when no answer arrived), `provider_code` the provider's
  own code when the service relayed one."""

  def __init__(self, message: str, *, code: str, retryable: bool, status: int | None = None, provider_code: str | None = None) -> None:
    super().__init__(message)
    self.code = code
    self.retryable = retryable
    self.status = status
    self.provider_code = provider_code


class ConsentOverError(BankFeedError):
  def __init__(self, message: str, *, status: int | None = None, provider_code: str | None = None) -> None:
    super().__init__(message, code=BANK_FEED_CONSENT_OVER, retryable=False, status=status, provider_code=provider_code)


class RateLimitedError(BankFeedError):
  """`retry_after_seconds`: until the next read may be accepted, when the service said."""

  def __init__(self, message: str, *, status: int | None = None, provider_code: str | None = None, retry_after_seconds: float | None = None) -> None:
    super().__init__(message, code=BANK_FEED_RATE_LIMITED, retryable=True, status=status, provider_code=provider_code)
    self.retry_after_seconds = retry_after_seconds


class BankThrottledError(BankFeedError):
  """The bank's short throttle (CONNECTOR_BANK_THROTTLED): too many requests in a moment, not the daily cap."""

  def __init__(self, message: str, *, status: int | None = None, provider_code: str | None = None, retry_after_seconds: float | None = None) -> None:
    super().__init__(message, code=BANK_FEED_THROTTLED, retryable=True, status=status, provider_code=provider_code)
    self.retry_after_seconds = retry_after_seconds


class ProviderUnavailableError(BankFeedError):
  def __init__(self, message: str, *, code: str, status: int | None = None, provider_code: str | None = None) -> None:
    super().__init__(message, code=code, retryable=True, status=status, provider_code=provider_code)


class BankFeedRefusedError(BankFeedError):
  def __init__(self, message: str, *, code: str, status: int | None = None, provider_code: str | None = None) -> None:
    super().__init__(message, code=code, retryable=False, status=status, provider_code=provider_code)
