"""Failures of a model call. Plain exceptions, as the SDK errors the TS let propagate: the caller's error mapping
decides what the user sees."""


class AiRequestError(Exception):
  """The backend could not be reached or answered with an HTTP error (the SDK's APIError)."""

  def __init__(self, message: str, status: int | None = None) -> None:
    super().__init__(message)
    self.status = status


class AiOutputError(Exception):
  """The backend answered, but not in the shape the call asked for."""


class NoOutputGeneratedError(AiOutputError):
  """The AI SDK's NoOutputGeneratedError: `result.output` of a generateText call with `Output.object` whose last step
  did not finish with 'stop' (length, content-filter, tool-calls, other), so no output was parsed."""

  def __init__(self, message: str = "No output generated.") -> None:
    super().__init__(message)


class NoObjectGeneratedError(AiOutputError):
  """The AI SDK's NoObjectGeneratedError: the step finished with 'stop' but its text was not JSON (Output.object's
  parseCompleteOutput)."""

  def __init__(self, message: str = "No object generated: could not parse the response.", text: str | None = None) -> None:
    super().__init__(message)
    self.text = text
