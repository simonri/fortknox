"""Calls to Kivra and Billo (src/lib/digital-mailboxes/http.ts). Owner values (RULINGS 1) until channels.api.06 ports the client."""

from typing import Literal

DIGITAL_MAILBOX_TIMEOUT_MS = 20_000


class DigitalMailboxApiError(Exception):
  """A failed call to Kivra or Billo. `provider_code` is the provider's own error code, when it sent one; the message never
  carries a response body."""

  def __init__(
    self,
    provider: Literal["kivra", "billo"],
    kind: Literal["auth", "not_found", "conflict", "rejected", "rate_limited", "unavailable", "network"],
    message: str,
    status: int | None = None,
    provider_code: str | None = None,
  ) -> None:
    super().__init__(message)
    self.provider = provider
    self.kind = kind
    self.status = status
    self.provider_code = provider_code
