"""Boolean deployment flags; port of src/lib/env/public-flags.ts.

Accounted read `NEXT_PUBLIC_*` flags through `flagEnabled(value)` so the Next.js bundler could not fold the Docker
sentinel away. Fortknox reads its flags from the environment at call time (pydantic settings), so the bundler
problem is gone, but the rule it encoded stays: a flag is on only for the exact string "true". TRUE, 1, yes and an
unsubstituted sentinel all read as off.
"""

_TRUTHY_VALUES = frozenset({"true"})


def flag_enabled(value: str | None) -> bool:
  """Whether a boolean flag is switched on: only the exact string "true" is."""
  return value is not None and value in _TRUTHY_VALUES


def is_self_hosted() -> bool:
  """Whether this is a self-hosted deployment (FORTKNOX_SELF_HOSTED, Accounted's NEXT_PUBLIC_SELF_HOSTED).

  Self-hosted disables forced MFA, session timeouts, analytics and the entitlement paywall, and lifts the hosted
  upload ceiling. Read at call time, never frozen at import.
  """
  from api.settings import settings

  return settings.is_self_hosted()
