"""Whether responses may carry per-phase timing headers (port of lib/observability/timing-headers.ts).

The route wrapper's `Server-Timing` (api.common.route_context) spells out how the request pipeline is built (an auth
round trip, company resolution, ...) and how long each step took, which an external scan reports as information
disclosure. Production therefore keeps only the structured log lines, which carry the same numbers; development and
tests keep the headers, and FORTKNOX_EXPOSE_TIMING_HEADERS=true turns them back on anywhere for a debugging session.

Accounted decided production by VERCEL_ENV, else NODE_ENV; Fortknox has the one FORTKNOX_ENV. The auth proxy's
`Server-Timing`/`X-Proxy-Timing` headers belong to src/proxy.ts (auth), which reads this when it is ported.
"""

from collections.abc import Mapping

from api.settings import Environment, settings


def should_expose_timing_headers(env: Mapping[str, str | None] | None = None) -> bool:
  """Read from `env` (FORTKNOX_EXPOSE_TIMING_HEADERS, FORTKNOX_ENV) when given, else from the settings on every call,
  so the opt-in applies without a restart of anything that reloads settings."""
  if env is None:
    expose, environment = settings.EXPOSE_TIMING_HEADERS, str(settings.ENV)
  else:
    expose, environment = env.get("FORTKNOX_EXPOSE_TIMING_HEADERS"), env.get("FORTKNOX_ENV")
  if expose == "true":
    return True
  return environment != Environment.production
