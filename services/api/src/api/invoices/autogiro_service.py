"""The company's Autogiro agreement (src/lib/invoices/autogiro/service.ts).

Stub (PLAN 4.10), needed by platform.tests.04 (tests/integrity/test_pg_autogiro.py); invoicing.api.15 ports it. The port
carries Accounted's autogiro_settings INSERT/UPDATE policies (company_id = the caller's active company and the caller
may write), which Fortknox has no RLS for (PLAN 4.1 step 4): a viewer or a member of another company is refused.
"""

from collections.abc import Mapping
from typing import Any

from api.common.port_stub import PortStub


async def save_autogiro_settings(session: Any, company_id: Any, settings_input: Mapping[str, str]) -> Any:
  raise PortStub("src/lib/invoices/autogiro/service.ts:saveAutogiroSettings")
