"""FX_MONTHLY_REVALUATION_ENABLED (Accounted's NEXT_PUBLIC_FX_MONTHLY_REVALUATION_ENABLED): the monthly FX revaluation.

Port of src/lib/env/fx-monthly-revaluation-switch.ts.

On only for exactly "true" (flag_enabled).
"""

from api.common.public_flags import flag_enabled
from api.settings import settings


def fx_monthly_revaluation_enabled() -> bool:
  return flag_enabled(settings.FX_MONTHLY_REVALUATION_ENABLED)
