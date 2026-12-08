"""CONTRACT_REVENUE_ENABLED (Accounted's NEXT_PUBLIC_CONTRACT_REVENUE_ENABLED): pågående arbeten under K3 kapitel 23.

Port of src/lib/env/contract-revenue-switch.ts.

On only for exactly "true" (flag_enabled).
"""

from api.common.public_flags import flag_enabled
from api.settings import settings


def contract_revenue_enabled() -> bool:
  return flag_enabled(settings.CONTRACT_REVENUE_ENABLED)
