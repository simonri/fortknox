import hashlib
import ipaddress
import math
import time
from collections.abc import Sequence

from ratelimit import RateLimitMiddleware, Rule
from ratelimit.backends.redis import RedisBackend
from ratelimit.types import ASGIApp, Receive, Scope, Send
from starlette.responses import JSONResponse

from api.common.ip import truncate_ip
from api.enums import RateLimitGroup
from api.mcp.auth import Auth0TokenVerifier
from api.redis import Redis, create_redis
from api.settings import Environment, settings

_rate_limit_redis: Redis | None = None


def _header(scope: Scope, name: bytes) -> str | None:
  for key, value in scope.get("headers", []):
    if key == name:
      return value.decode("latin-1").strip()
  return None


def _is_public(ip: str) -> bool:
  try:
    return ipaddress.ip_address(ip).is_global
  except ValueError:
    return False


_TAILNET = ipaddress.ip_network("100.64.0.0/10")


def _is_tailnet(ip: str) -> bool:
  try:
    return ipaddress.ip_address(ip) in _TAILNET
  except ValueError:
    return False


def client_ip(scope: Scope) -> str | None:
  """The real client IP behind Cloudflare → Traefik.

  Traefik sets X-Real-IP to its direct peer. For traffic through the
  Cloudflare tunnel that peer is the private cloudflared container, so the
  client is in CF-Connecting-IP. Anything else reached Traefik directly, and
  X-Real-IP is already the client — CF-Connecting-IP from such a request is
  attacker-controlled and ignored.
  """
  real_ip = _header(scope, b"x-real-ip")
  # A tailnet peer reached Traefik directly too; it could otherwise pick any CF-Connecting-IP for itself.
  if real_ip and (_is_public(real_ip) or _is_tailnet(real_ip)):
    return real_ip
  cf_ip = _header(scope, b"cf-connecting-ip")
  if cf_ip and _is_public(cf_ip):
    return cf_ip
  client = scope.get("client")
  return client[0] if client else None


# The unauthenticated client telemetry sink (POST /log) is counted per /24 (IPv6 /48): enough to bound log flooding
# from one network without keeping the full address (Accounted's checkRateLimit prefix 'client-log').
CLIENT_LOG_PATH = "/log"
CLIENT_LOG_LIMIT_PER_MINUTE = 30


async def _authenticate(scope: Scope) -> tuple[str, RateLimitGroup]:
  if scope.get("path") == CLIENT_LOG_PATH:
    return "client-log:" + (truncate_ip(client_ip(scope)) or "unknown"), RateLimitGroup.default
  # Every Claude user's MCP calls come from Anthropic's addresses, so they are counted per user instead: one user's
  # burst then can't use up everyone's budget. Only for a token that verifies: a made-up one per request would
  # otherwise get a fresh budget each time, so those count against the address.
  authorization = _header(scope, b"authorization")
  if scope.get("path") == "/mcp" and authorization and authorization.lower().startswith("bearer "):
    access = await Auth0TokenVerifier().verify_token(authorization[7:].strip())
    if access is not None and access.subject:
      return "user:" + hashlib.sha256(access.subject.encode()).hexdigest()[:32], RateLimitGroup.default
  return client_ip(scope) or "unknown", RateLimitGroup.default


# First matching pattern wins, so costly endpoints come before the catch-all.
_PRODUCTION_RULES: dict[str, Sequence[Rule]] = {
  # 30 a minute per /24, as Accounted's /api/log.
  r"^/log$": [Rule(group=RateLimitGroup.default, minute=CLIENT_LOG_LIMIT_PER_MINUTE, zone="client-log")],
  # Per access token (see _authenticate): a conversation's tool calls come in bursts.
  r"^/mcp$": [Rule(group=RateLimitGroup.default, minute=120, hour=2000, zone="mcp")],
  "^/v1": [
    Rule(group=RateLimitGroup.restricted, minute=60, zone="api"),
    Rule(group=RateLimitGroup.default, minute=500, zone="api"),
    Rule(group=RateLimitGroup.web, second=100, zone="api"),
    Rule(group=RateLimitGroup.elevated, second=100, zone="api"),
  ],
}


TOO_MANY_REQUESTS_SV = "För många förfrågningar. Försök igen om en stund."


def on_blocked(retry_after: int) -> ASGIApp:
  """429 for a blocked request. The client telemetry sink answers with Accounted's checkRateLimit body; every other
  route keeps the middleware's empty one."""

  async def blocked(scope: Scope, receive: Receive, send: Send) -> None:
    if scope.get("path") == CLIENT_LOG_PATH:
      # checkRateLimit's headers (lib/auth/rate-limit-http.ts): Reset is the window end in epoch seconds, and a
      # blocked request has nothing left.
      wait = max(1, retry_after)
      headers = {
        "Retry-After": str(wait),
        "X-RateLimit-Limit": str(CLIENT_LOG_LIMIT_PER_MINUTE),
        "X-RateLimit-Remaining": "0",
        "X-RateLimit-Reset": str(math.ceil(time.time() + wait)),
      }
      response = JSONResponse({"error": TOO_MANY_REQUESTS_SV}, status_code=429, headers=headers)
      await response(scope, receive, send)
      return
    await send({"type": "http.response.start", "status": 429, "headers": [(b"retry-after", str(retry_after).encode("ascii"))]})
    await send({"type": "http.response.body", "body": b"", "more_body": False})

  return blocked


def get_middleware(app: ASGIApp) -> RateLimitMiddleware:
  global _rate_limit_redis
  match settings.ENV:
    case Environment.production:
      rules = _PRODUCTION_RULES
    case _:
      rules = {}
  _rate_limit_redis = create_redis("rate-limit")
  return RateLimitMiddleware(app, _authenticate, RedisBackend(_rate_limit_redis), rules, on_blocked=on_blocked)


async def dispose_redis() -> None:
  global _rate_limit_redis
  if _rate_limit_redis is not None:
    await _rate_limit_redis.close(True)
    _rate_limit_redis = None


__all__ = ["dispose_redis", "get_middleware"]
