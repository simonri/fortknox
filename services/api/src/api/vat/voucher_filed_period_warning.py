"""The VAT block's warning on a posting into an already filed VAT period (src/lib/vat/voucher-filed-period-warning.ts).

Stub (PLAN 4.10), needed by platform.api.09 (api.common.composition.voucher_block_warnings); vat.api.03 ports it.
"""

from typing import Any

from api.common.port_stub import PortStub


async def filed_period_voucher_warning(session: Any, company_id: Any, input: Any, subject: str = "voucher") -> Any:  # noqa: A002 (the TS name)
  raise PortStub("src/lib/vat/voucher-filed-period-warning.ts:filedPeriodVoucherWarning")
