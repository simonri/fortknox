"""The system token cache (system-auth/token-provider.ts): one token for every tenant, never per company (the company is
addressed in each request's path). Client Credentials has no refresh token: an expired token is minted again. The API
client maps SystemAuthUnavailableError to SYSTEM_AUTH_FAILED."""

import asyncio
import time

from api.common.logger import create_logger
from api.skatteverket.system_auth import transport
from api.skatteverket.system_auth.config import get_system_scopes, is_system_auth_configured
from api.skatteverket.system_auth.transport import SystemTokenResult

log = create_logger("skatteverket-system-auth")

REFRESH_MARGIN_MS = 5 * 60 * 1000


class SystemAuthUnavailableError(Exception):
  name = "SystemAuthUnavailableError"


_cached: SystemTokenResult | None = None
_in_flight: asyncio.Future[str] | None = None


async def _mint() -> str:
  global _cached, _in_flight
  try:
    result = await transport.get_system_auth_transport().fetch_token(get_system_scopes())
    _cached = result
    return result.access_token
  except Exception as err:
    log.warn("system token minting failed", {"error": str(err)})
    if isinstance(err, SystemAuthUnavailableError):
      raise
    raise SystemAuthUnavailableError(str(err)) from err
  finally:
    _in_flight = None


async def get_system_access_token() -> str:
  global _in_flight
  if not is_system_auth_configured():
    raise SystemAuthUnavailableError("Systemautentiseringen mot Skatteverket är inte konfigurerad i denna miljö.")
  if _cached and _cached.expires_at > time.time() * 1000 + REFRESH_MARGIN_MS:
    return _cached.access_token
  # Coalesce concurrent mints: the crons fan out per company and must not hammer the token endpoint.
  if _in_flight is None or _in_flight.get_loop() is not asyncio.get_running_loop():
    _in_flight = asyncio.ensure_future(_mint())
  return await asyncio.shield(_in_flight)


def invalidate_system_token() -> None:
  """Drop the cached token (after a 401 on a system-mode request)."""
  global _cached
  _cached = None


def reset_system_token_cache_for_tests() -> None:
  global _cached, _in_flight
  _cached = None
  _in_flight = None
