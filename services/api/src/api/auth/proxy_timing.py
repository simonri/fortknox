"""Per-request timing for the auth session gate (port of src/lib/supabase/proxy-timing.ts).

The gate (api.auth.proxy) runs in front of every page decision and every /api request and makes several sequential
lookups (the session-timeout state, the active-company resolution, MFA factor lookups). These helpers give it the same
Server-Timing header and one structured "proxy completed" log line per request that the route wrapper
(api.common.route_context) gives API calls. Pure functions only.

Accounted's `authMs` timed the getUser() round trip to Supabase Auth. Fortknox verifies the Auth0 token in the
request_user dependency, which FastAPI resolves before the gate's adapters run, so that verification is not timed here;
the adapters (api.auth.session_gate) time the account lookups that stand in for getUser (the erased-account check and
the user row) under `authMs` (DECISIONS 2026-11-16, auth.api.03 fix round).
"""

import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Literal

from api.common.invariants.uuid import UUID_PATTERN
from api.common.js_regex import js_re

type ProxyRequestKind = Literal["api", "prefetch", "rsc", "page"]
type ProxyTimingKey = Literal["authMs", "sessionMs", "companyMs", "mfaMs"]

# Header used on /api responses. The route wrapper owns `Server-Timing` on API routes, so the gate's numbers travel on
# a separate header there; on page responses nothing else sets Server-Timing and the gate uses the standard header.
PROXY_TIMING_HEADER = "X-Proxy-Timing"


@dataclass(slots=True)
class ProxyTimings:
  # Resolving the caller's account (Accounted: supabase.auth.getUser(), a network round trip to Supabase Auth).
  authMs: int = 0
  # Session-timeout state: the Redis slot read, HMAC verify and auto_logout read.
  sessionMs: int = 0
  # The active-company resolution incl. write-back.
  companyMs: int = 0
  # The MFA factor lookup.
  mfaMs: int = 0

  def as_dict(self) -> dict[str, int]:
    return {"authMs": self.authMs, "sessionMs": self.sessionMs, "companyMs": self.companyMs, "mfaMs": self.mfaMs}


def create_proxy_timings() -> ProxyTimings:
  return ProxyTimings()


def now_ms() -> int:
  """Wall-clock milliseconds, the resolution of Date.now()."""
  return int(time.time() * 1000)


async def timed[T](timing: ProxyTimings, key: ProxyTimingKey, fn: Callable[[], Awaitable[T]]) -> T:
  """Run `fn` and add its wall time to `timing[key]` (accumulates on repeats, and on a raise)."""
  start = now_ms()
  try:
    return await fn()
  finally:
    setattr(timing, key, getattr(timing, key) + now_ms() - start)


def _header(headers: Mapping[str, str], name: str) -> str | None:
  """A case-insensitive header lookup, as on the Fetch `Headers` interface."""
  lowered = name.lower()
  for key, value in headers.items():
    if key.lower() == lowered:
      return value
  return None


def classify_proxy_request(pathname: str, headers: Mapping[str, str]) -> ProxyRequestKind:
  """Which kind of request the gate is fronting. Prefetch and RSC requests are recognised by the headers the app
  router sends (`Next-Router-Prefetch: 1`, `RSC: 1`)."""
  if pathname.startswith("/api"):
    return "api"
  if _header(headers, "next-router-prefetch") == "1":
    return "prefetch"
  if _header(headers, "rsc") == "1":
    return "rsc"
  return "page"


def should_log_proxy_completion(kind: ProxyRequestKind, brought_session: bool) -> bool:
  """Whether the gate writes its "proxy completed" line for this request. An /api request that brings no web session
  (a Bearer MCP or v1 call, a cron, a webhook, the OAuth token endpoint) costs the gate nothing: its line said nothing
  the route's own line does not, and was half of the MCP endpoint's log volume. Pages always log, signed in or not.

  Accounted read the session from its cookie names (`sb-<ref>-auth-token` or a `.N` chunk); Fortknox's web session is
  the Auth0 bearer of the web app, so the gate says whether the request brought one (api.auth.proxy)."""
  if kind != "api":
    return True
  return brought_session


_NUMERIC_RE = js_re(r"^\d+$")
# Prefixes whose tail is a secret (invite tokens, payslip links, PKCE).
_TOKEN_PREFIXES = ("/invite", "/payslip", "/auth")


def proxy_route_template(pathname: str) -> str:
  """Collapse a concrete pathname to a loggable route template: UUIDs become `:id`, numbers `:n`, long opaque
  segments `:token`, and paths under the token-carrying prefixes are cut to the prefix so a secret never lands in a
  log line."""
  for prefix in _TOKEN_PREFIXES:
    if pathname == prefix or pathname.startswith(f"{prefix}/"):
      return f"{prefix}/*"

  def segment(part: str) -> str:
    if part == "":
      return part
    if UUID_PATTERN.search(part):
      return ":id"
    if _NUMERIC_RE.search(part):
      return ":n"
    # JS string length counts UTF-16 code units.
    if len(part.encode("utf-16-le")) // 2 >= 24:
      return ":token"
    return part

  return "/".join(segment(part) for part in pathname.split("/")) or "/"


def format_proxy_server_timing(timing: ProxyTimings, total_ms: int) -> str:
  """`Server-Timing` value: one `mw-*` metric per phase plus the total."""
  return ", ".join(
    [
      f"mw-auth;dur={timing.authMs}",
      f"mw-session;dur={timing.sessionMs}",
      f"mw-company;dur={timing.companyMs}",
      f"mw-mfa;dur={timing.mfaMs}",
      f"mw-total;dur={total_ms}",
    ]
  )
