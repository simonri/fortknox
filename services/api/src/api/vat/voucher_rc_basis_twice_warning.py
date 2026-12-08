"""The VAT block's warning on a reverse-charge basis posted twice (src/lib/vat/voucher-rc-basis-twice-warning.ts).

Stub (PLAN 4.10), needed by platform.api.09 (api.common.composition.voucher_block_warnings); vat.api.03 ports it.
"""

from typing import Any

from api.common.port_stub import PortStub


async def rc_basis_twice_voucher_warning(session: Any, company_id: Any, input: Any) -> Any:  # noqa: A002 (the TS name)
  raise PortStub("src/lib/vat/voucher-rc-basis-twice-warning.ts:rcBasisTwiceVoucherWarning")
