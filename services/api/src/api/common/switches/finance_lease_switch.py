"""FINANCE_LEASE_ENABLED (Accounted's NEXT_PUBLIC_FINANCE_LEASE_ENABLED): the register of finansiella leasingavtal. Port of src/lib/env/finance-lease-switch.ts.

On only for exactly "true" (flag_enabled).
"""

from api.common.public_flags import flag_enabled
from api.settings import settings


def finance_lease_enabled() -> bool:
  return flag_enabled(settings.FINANCE_LEASE_ENABLED)
