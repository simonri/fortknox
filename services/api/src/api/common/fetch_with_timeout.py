"""Thin `fetch` wrapper that aborts after a deadline (port of lib/http/fetch-with-timeout.ts).

Used by OAuth token endpoints where a hung provider would otherwise hold the request indefinitely. The Skatteverket
callback also relies on `FetchTimeoutError` to tell a hung token exchange (where the 5-minute BankID auth code may
expire mid-call) from other failures.

The TS class is `TimeoutError`; in Python that name is the builtin, so the class is `FetchTimeoutError`, a subclass
of the builtin whose `name` reads 'TimeoutError' as the TS's did. `is_timeout_error` stays name-based, as in the TS.
"""

from dataclasses import dataclass

import httpx

from api.common import fetch as fetch_module
from api.common.abort import AbortSignal
from api.common.fetch import FetchInit
from api.common.js_error import error_name


class FetchTimeoutError(TimeoutError):
  name = "TimeoutError"
  js_name = "TimeoutError"


def is_timeout_error(error: object) -> bool:
  return isinstance(error, BaseException) and error_name(error) in ("TimeoutError", "AbortError")


OAUTH_TIMEOUT_MS = 10_000
OAUTH_REVOKE_TIMEOUT_MS = 5_000
SKATTEVERKET_EXCHANGE_TIMEOUT_MS = 8_000


@dataclass(frozen=True, slots=True)
class FetchWithTimeoutOptions:
  timeout_ms: int
  description: str


async def fetch_with_timeout(url: str, init: FetchInit, options: FetchWithTimeoutOptions) -> httpx.Response:
  timeout_ms, description = options.timeout_ms, options.description
  timeout_signal = AbortSignal.timeout(timeout_ms)
  caller_signal = init.get("signal")
  signal = AbortSignal.any([caller_signal, timeout_signal]) if caller_signal is not None else timeout_signal
  try:
    return await fetch_module.fetch(url, {**init, "signal": signal})
  except Exception as err:
    if timeout_signal.aborted and error_name(err) in ("TimeoutError", "AbortError"):
      raise FetchTimeoutError(f"{description} timed out after {timeout_ms}ms") from err
    raise
