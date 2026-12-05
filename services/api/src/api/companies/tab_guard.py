"""The server half of the tab guard (src/lib/company/tab-guard.ts, tenancy.api.04): a write from a browser tab that
shows another company than the one the session has active is refused before anything runs.

Stub (PLAN 4.10) with the TS body: tenancy owns the port; with_route_context's tab check (platform.delta.03) needs it
on every request, and the check is pure, so the stub answers as the TS does rather than raising PortStub. Paths are
Fortknox's, without Accounted's /api prefix.
"""

from api.common.zod import js_trim

# The request header a tab names the company it shows in.
TAB_COMPANY_HEADER = "x-tab-company-id"

# The response header the server names the company it acted on in.
ACTIVE_COMPANY_HEADER = "x-active-company-id"

# The company switch: how the mismatch dialog's exits get out, so it is never refused.
COMPANY_SWITCH_PATH = "/company/switch"

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def should_refuse_for_tab_company(*, method: str | None, pathname: str, tab_company_header: str | None, active_company_id: str) -> bool:
  """Whether a request must be refused because the tab that sent it shows another company than the one the session
  has active. Only a mutating request that names a company (TAB_COMPANY_HEADER) can be refused; the company switch
  itself never is."""
  if (method or "GET").upper() in _SAFE_METHODS:
    return False
  if pathname == COMPANY_SWITCH_PATH:
    return False
  claimed = js_trim(tab_company_header) if tab_company_header is not None else None
  if not claimed:
    return False
  return claimed != active_company_id
