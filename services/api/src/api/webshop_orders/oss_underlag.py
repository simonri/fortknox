"""The OSS underlag of a quarter (src/lib/webshop-orders/oss-underlag.ts).

Stub (PLAN 4.10): webshops.api.08 ports the file. Needed by webshops.api.06 (the two OSS underlag routes).
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.logging import Logger


async def get_oss_underlag(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: Mapping[str, Any], *, log: Logger) -> dict[str, Any]:
  """getOssUnderlag: input year, quarter; `{ok: True, data}` or `{ok: False, code: OSS_UNDERLAG_FAILED, details}`. data, in the
  TS's keys: period, rows, corrections, totals, rates, ledger_vat_sek, unaccounted, refund_vouchers, accounts, warnings,
  nil_return."""
  raise PortStub("src/lib/webshop-orders/oss-underlag.ts:getOssUnderlag")
