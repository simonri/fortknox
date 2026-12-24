"""Reverse-charge basis per verifikat (src/lib/reports/rc-basis-gaps.ts).

Stub (PLAN 4.10): reports.api.07 ports the file. Needed by vat.api.03 (api.vat.voucher_rc_basis_twice_warning).
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, TypedDict

from api.common.port_stub import PortStub


class RcBasisCountedTwice(TypedDict):
  """A verifikat whose lines declare one reverse-charge purchase twice in rutor 20-24."""

  own_ruta_accounts: list[str]  # Debited accounts that report their own ruta 20-24 and are no BAS basis account, sorted.
  basis_accounts: list[str]  # Debited BAS basis accounts (44xx/45xx), sorted.
  reported_basis_amount: Decimal  # Net basis the lines report in rutor 20-24, every momssats together.
  expected_basis_amount: Decimal  # The basis the lines' fiktiv moms is computed on (moms / sats, summed).


def rc_basis_counted_twice(lines: Sequence[Mapping[str, Any]], accounts: Mapping[str, Any]) -> RcBasisCountedTwice | None:
  """rcBasisCountedTwice: the lines report more basis than their fiktiv moms is computed on, because a 45xx/4598 pair sits
  beside a line on an account that reports ruta 20-24 itself. `accounts` is fetch_dynamic_vat_accounts' answer."""
  raise PortStub("src/lib/reports/rc-basis-gaps.ts:rcBasisCountedTwice")
