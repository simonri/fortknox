"""TIC's shapes (src/extensions/general/tic/lib/tic-types.ts). Only its error so far; the Lens documents are company_lookup.api.03's."""


class TICAPIError(Exception):
  """A TIC call that failed: the upstream status when there was one, and a code (NOT_CONFIGURED, RATE_LIMIT_EXCEEDED, TIMEOUT,
  TOKEN_EXPIRED) when the failure has a name of its own."""

  def __init__(self, message: str, status_code: int | None = None, code: str | None = None) -> None:
    super().__init__(message)
    self.message = message
    self.status_code = status_code
    self.code = code
