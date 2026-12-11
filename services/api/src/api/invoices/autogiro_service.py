"""The company's Autogiro agreement (src/lib/invoices/autogiro/service.ts).

Stub (PLAN 4.10), needed by platform.tests.04 (tests/integrity/test_pg_autogiro.py); invoicing.api.15 ports it. The port
carries Accounted's autogiro_settings INSERT/UPDATE policies (company_id = the caller's active company and the caller
may write), which Fortknox has no RLS for (PLAN 4.1 step 4): a viewer or a member of another company is refused. The
mandate and debit-file writers carry the same policies of autogiro_mandates (INSERT/UPDATE), autogiro_files (INSERT)
and autogiro_debits (INSERT/UPDATE), whose db_objects rows the platform module gate tracks on these stubs.
"""

from collections.abc import Mapping
from typing import Any

from api.common.port_stub import PortStub


async def save_autogiro_settings(session: Any, company_id: Any, settings_input: Mapping[str, str]) -> Any:
  raise PortStub("src/lib/invoices/autogiro/service.ts:saveAutogiroSettings")


async def add_existing_mandate(session: Any, company_id: Any, input_: Mapping[str, str]) -> Any:
  """addExistingMandate (linkMandate and cancelMandate write the same rows): `{ok, mandate}` or `{ok: False, code}`."""
  raise PortStub("src/lib/invoices/autogiro/service.ts:addExistingMandate")


async def create_debit_file(session: Any, company_id: Any, user_id: Any, input_: Mapping[str, Any]) -> Any:
  """createDebitFile: writes the autogiro_files row and its autogiro_debits (withdrawDebitFile updates both)."""
  raise PortStub("src/lib/invoices/autogiro/service.ts:createDebitFile")
