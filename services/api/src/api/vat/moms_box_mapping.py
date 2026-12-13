"""The momsdeklaration ruta a revenue account reports in (src/lib/vat/moms-box-mapping.ts).

Stub (PLAN 4.10), needed by bookkeeping.delta.08 (test_category_revenue_account's ruta cases); vat.api.01 ports it.
"""

from api.common.port_stub import PortStub


def get_box_for_account(account: str) -> str | None:
  raise PortStub("src/lib/vat/moms-box-mapping.ts:getBoxForAccount")
