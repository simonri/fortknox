"""The release flag of the K3 iXBRL document (src/lib/bokslut/ixbrl/k3-release.ts): FORTKNOX_K3_IXBRL_ENABLED, default off.

Off, no K3 iXBRL input is built and no K3 document is offered (capabilities.py keeps K3's ixbrl_preview and connected_filing
off). It is switched on only after the independent review of the K3 document and Bolagsverket's test of K3 files, and it sits on
top of the connected-filing release gate (FORTKNOX_BOLAGSVERKET_FILING_ENABLED), never instead of it.

It also requires the K3 årsredovisning itself to be released (FORTKNOX_K3_ARSREDOVISNING_ENABLED, annual_report/k3_release.py):
the iXBRL document is the same årsredovisning in another format, so it never exists while the K3 report is still a watermarked
granskningsutkast. Every K3 iXBRL gate reads this one function, so flipping only the iXBRL flag opens nothing.
"""

from api.annual_report.k3_release import k3_arsredovisning_enabled
from api.common.public_flags import flag_enabled
from api.settings import settings


def k3_ixbrl_enabled() -> bool:
  return k3_arsredovisning_enabled() and flag_enabled(settings.K3_IXBRL_ENABLED)
