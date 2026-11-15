"""Failures of a model call. Plain exceptions, as the SDK errors the TS let propagate: the caller's error mapping
decides what the user sees."""


class AiRequestError(Exception):
  """The backend could not be reached or answered with an HTTP error (the SDK's APIError)."""

  def __init__(self, message: str, status: int | None = None) -> None:
    super().__init__(message)
    self.status = status


class AiOutputError(Exception):
  """The backend answered, but not in the shape the call asked for."""
