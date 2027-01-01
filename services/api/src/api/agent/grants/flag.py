"""The master switch for grants (port of src/lib/grants/flag.ts), the setting FORTKNOX_GRANT_SUGGESTIONS, off by default.

Off means the whole feature is off: the grant-suggestion detector does not run, the create_grant executor refuses (GRANTS_SWITCHED_OFF)
whoever staged the operation, and the staging door never asks claim_company_grant, so grants that exist stop applying. Revoking and pausing
stay possible: both only take authority away.
"""

from api.settings import settings


def grants_enabled() -> bool:
  return settings.GRANT_SUGGESTIONS
