"""Cross-tab active-company guard, server side (port of shouldRefuseForTabCompany and the header names of
src/lib/company/tab-guard.ts; the browser half is apps/web/src/lib/company/tab-guard.ts).

The active company is one user_preferences row per user, shared by every tab. A tab names the company it renders in
TAB_COMPANY_HEADER on its API requests; a write naming another company than the session's active one is refused, so a
stale tab cannot post into the books of the company another tab switched to. ACTIVE_COMPANY_HEADER is the response
header naming the company the server acted on.
"""

TAB_COMPANY_HEADER = "x-tab-company-id"
ACTIVE_COMPANY_HEADER = "x-active-company-id"

# The route every company switch persists through: Fortknox's path, Accounted's /api/company/switch without /api.
COMPANY_SWITCH_PATH = "/company/switch"

# The ACTIVE_COMPANY_CHANGED entry of Accounted's structured-errors.ts at the pin. error_registry.py was generated
# before the code existed; the refusing doors pass these until platform regenerates it (FOLLOWUPS).
ACTIVE_COMPANY_CHANGED_STATUS = 409
ACTIVE_COMPANY_CHANGED_MESSAGE_SV = "Aktivt företag har bytts i en annan flik."
ACTIVE_COMPANY_CHANGED_MESSAGE_EN = "The active company was switched in another tab."

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def should_refuse_for_tab_company(*, method: str | None, pathname: str, tab_company_header: str | None, active_company_id: str) -> bool:
  """Whether a request must be refused because the tab that sent it shows another company than the session's active
  one. Only a mutating request that names a company can be refused; the company switch never is, as it is how the
  guard dialog's exits get out."""
  if (method or "GET").upper() in _SAFE_METHODS:
    return False
  if pathname == COMPANY_SWITCH_PATH:
    return False
  claimed = (tab_company_header or "").strip()
  if not claimed:
    return False
  return claimed != active_company_id
