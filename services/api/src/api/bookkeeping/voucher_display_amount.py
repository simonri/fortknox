"""The amount a verifikat shows in an overview (src/lib/bookkeeping/voucher-display-amount.ts, bookkeeping.api.16).

A typed stub until bookkeeping ports it (RULINGS 1); platform's port of tests/pg/shown-amount-order.ts needs it.
"""

from collections.abc import Mapping, Set
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from api.common.port_stub import PortStub


@dataclass(frozen=True, slots=True)
class VoucherDisplayAmount:
  amount: Decimal
  debit_total: Decimal
  basis: Literal["money", "total"]


def voucher_display_amount(entry: Mapping[str, Any], extra_money_accounts: Set[str] | None = None) -> VoucherDisplayAmount:
  raise PortStub("src/lib/bookkeeping/voucher-display-amount.ts:voucherDisplayAmount")
