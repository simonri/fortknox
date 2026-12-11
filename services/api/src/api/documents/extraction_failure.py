"""Why a document reading came back with nothing, as far as anything after it needs to know (port of
src/lib/documents/inbox-extraction/extraction-failure.ts, ported early by documents.delta.02): the AI provider could
not take the call (`provider_unavailable`), or anything else (`error`).

Only the first is worth reading again by itself. A provider outage says nothing about the document: on 2026-10-26
Bedrock answered 08:35-11:29 UTC with `503 Bedrock is unable to process your request.`, and every upload in that window
looked exactly like an unreadable document. A parse or schema failure, a refused document (400), expired credentials
or a missing model fail the same way on every attempt; those stay visible as before and are never retried into
silence.

The TS read JS error objects; here an error is an exception or a mapping, read by attribute or key alike. Python's
own transport failures stand in for Node's socket codes: an OSError's errno name and any httpx.TransportError on the
chain (DECISIONS, documents.delta.02). The chain is `lastError`, then `cause` or `__cause__` (`raise ... from e`).
"""

import errno
import math
import re
from collections.abc import Mapping
from typing import Any, Literal

import httpx

type ExtractionFailure = Literal["provider_unavailable", "error"]

_MISSING = object()


def _is_unavailable_status(status: float) -> bool:
  """408 request timeout, 429 throttling, every 5xx (529 is Anthropic's overloaded_error, 503 Bedrock's "unable to
  process your request")."""
  return status in (408, 429) or 500 <= status <= 599


# The error `type` in an Anthropic error body ({ error: { type } }).
UNAVAILABLE_ERROR_TYPES = frozenset({"overloaded_error", "api_error", "rate_limit_error", "timeout_error"})

# Class names, for errors that carry no status: the Anthropic SDK's connection errors, the AWS-shaped Bedrock
# exceptions, and a call our own time limit ended (api.ai.call_limit): a call that gave no answer in time says nothing
# about the document.
UNAVAILABLE_ERROR_NAMES = frozenset(
  {
    "AiCallTimeoutError",
    "APIConnectionError",
    "APIConnectionTimeoutError",
    "RateLimitError",
    "InternalServerError",
    "ThrottlingException",
    "ServiceUnavailableException",
    "InternalServerException",
    "ModelNotReadyException",
    "ModelTimeoutException",
  }
)

# Socket and DNS failures from Node and undici, usually on a fetch error's cause.
NETWORK_ERROR_CODES = frozenset(
  {
    "ECONNRESET",
    "ECONNREFUSED",
    "ECONNABORTED",
    "ETIMEDOUT",
    "EPIPE",
    "ENOTFOUND",
    "EAI_AGAIN",
    "ENETUNREACH",
    "EHOSTUNREACH",
    "UND_ERR_SOCKET",
    "UND_ERR_CLOSED",
    "UND_ERR_CONNECT_TIMEOUT",
    "UND_ERR_HEADERS_TIMEOUT",
    "UND_ERR_BODY_TIMEOUT",
  }
)

UNAVAILABLE_MESSAGE = re.compile(
  r"unable to process your request|overloaded|too many requests|throttl|service unavailable|temporarily unavailable|rate limit|fetch failed"
  + r"|socket hang up|connection error|request timed out",
  re.IGNORECASE,
)


def _is_record(value: object) -> bool:
  return value is not None and not isinstance(value, str | bytes | int | float | bool)


def _get(record: object, key: str) -> Any:
  if isinstance(record, Mapping):
    return record.get(key, _MISSING)
  return getattr(record, key, _MISSING)


def _finite_number(value: object) -> float | None:
  if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value):
    return value
  return None


def _status_of(err: object) -> float | None:
  # AiRequestError and the Anthropic SDK: status. AI SDK (OpenAI-compatible): statusCode. AWS SDK: $metadata.httpStatusCode,
  # botocore's ClientError: response.ResponseMetadata.HTTPStatusCode.
  metadata = _get(err, "$metadata")
  response = _get(err, "response")
  response_metadata = _get(response, "ResponseMetadata") if isinstance(response, Mapping) else _MISSING
  for value in (
    _get(err, "status"),
    _get(err, "statusCode"),
    _get(err, "status_code"),
    _get(metadata, "httpStatusCode") if _is_record(metadata) else _MISSING,
    _get(response_metadata, "HTTPStatusCode") if isinstance(response_metadata, Mapping) else _MISSING,
  ):
    number = _finite_number(value)
    if number is not None:
      return number
  return None


def _error_type_of(err: object) -> str | None:
  body = _get(err, "error")
  if not _is_record(body) or body is _MISSING:
    return None
  inner = _get(body, "error")
  if _is_record(inner) and inner is not _MISSING and isinstance(_get(inner, "type"), str):
    return _get(inner, "type")
  body_type = _get(body, "type")
  return body_type if isinstance(body_type, str) else None


def _code_of(err: object) -> object:
  code = _get(err, "code")
  if isinstance(code, str):
    return code
  if isinstance(err, OSError) and err.errno is not None:
    return errno.errorcode.get(err.errno)
  return None


def _names_of(err: object) -> list[str]:
  names: list[str] = []
  name = _get(err, "name")
  if isinstance(name, str):
    names.append(name)
  response = _get(err, "response")
  if isinstance(response, Mapping) and isinstance(response.get("Error"), Mapping) and isinstance(response["Error"].get("Code"), str):
    names.append(response["Error"]["Code"])
  if not isinstance(err, Mapping):
    names.append(type(err).__name__)
  return names


def _message_of(err: object) -> object:
  message = _get(err, "message")
  if isinstance(message, str):
    return message
  if isinstance(err, BaseException):
    return str(err)
  return None


def _looks_unavailable(err: object, depth: int) -> bool:
  if depth > 4 or not _is_record(err):
    return False
  # A status is decisive: a 400 whose text happens to say "unable to process" is a document the provider refused, not
  # an outage.
  status = _status_of(err)
  if status is not None:
    return _is_unavailable_status(status)
  error_type = _error_type_of(err)
  if error_type and error_type in UNAVAILABLE_ERROR_TYPES:
    return True
  if _code_of(err) in NETWORK_ERROR_CODES or isinstance(err, httpx.TransportError):
    return True
  if any(name in UNAVAILABLE_ERROR_NAMES for name in _names_of(err)):
    return True
  message = _message_of(err)
  if isinstance(message, str) and UNAVAILABLE_MESSAGE.search(message):
    return True
  # The AI SDK wraps its own retries in a RetryError whose lastError is the call's.
  last_error = _get(err, "lastError")
  if last_error is not _MISSING and _looks_unavailable(last_error, depth + 1):
    return True
  cause = _get(err, "cause")
  if cause is _MISSING and isinstance(err, BaseException):
    cause = err.__cause__
  return _looks_unavailable(None if cause is _MISSING else cause, depth + 1)


def classify_extraction_error(err: object, deadline_reached: bool = False) -> ExtractionFailure:
  """Classify a thrown extraction call. `deadline_reached` is true when the reading's own deadline aborted it: that
  counts as the provider being unavailable."""
  if deadline_reached:
    return "provider_unavailable"
  return "provider_unavailable" if _looks_unavailable(err, 0) else "error"


__all__ = ["ExtractionFailure", "classify_extraction_error"]
