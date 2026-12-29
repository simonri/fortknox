"""FORMATION_SHAREHOLDER_AGREEMENT_ENABLED: the aktieägaravtal template in the formation package (port of
src/lib/formation/flags.ts). Off until a lawyer has read the template (the formation plan's condition); every other
document is on with the feature."""

from api.common.public_flags import flag_enabled
from api.settings import settings


def shareholder_agreement_enabled() -> bool:
  return flag_enabled(settings.FORMATION_SHAREHOLDER_AGREEMENT_ENABLED)
