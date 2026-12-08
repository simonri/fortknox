"""Server half of src/lib/company/tab-guard.ts (tenancy): stubs until tenancy ports it.

The header names are value stubs (RULINGS ruling 1), pinned by
tests/integrations_core/test_extension_dispatcher.py::TestOwnerValues. The extension dispatcher stamps
ACTIVE_COMPANY_HEADER on every answer after the company resolved, as Accounted's did.
"""

from api.common.port_stub import PortStub

# The company a browser tab shows, sent on its writes.
TAB_COMPANY_HEADER = "x-tab-company-id"
# The company the server acted on, named on the answer.
ACTIVE_COMPANY_HEADER = "x-active-company-id"


def should_refuse_for_tab_company(*, method: str | None, pathname: str, tab_company_header: str | None, active_company_id: str) -> bool:
  """Whether a write must be refused because the tab that sent it shows another company than the session's active one."""
  raise PortStub("src/lib/company/tab-guard.ts:shouldRefuseForTabCompany")
