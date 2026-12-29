"""Defaults for the ingående balans verifikat of an SIE import (port of src/lib/import/opening-balance-defaults.ts).

It is booked before the file's own vouchers, so in one of their series it would take the first number and shift every
voucher one above its number in the source system."""

from collections.abc import Iterable, Mapping, Sequence
from typing import Any
from uuid import UUID

from api.common.zod import js_trim

# The series the import's other system voucher (the migration adjustment) uses.
DEFAULT_OPENING_BALANCE_SERIES = "M"

# Tried in order. Letters with a conventional meaning in Swedish bookkeeping (A, B, F, I, J, L, N, U) are left out.
_SERIES_CANDIDATES = "MOPQRSTVWXYZ"


def default_opening_balance_series(series_in_file: Iterable[str]) -> str:
  """defaultOpeningBalanceSeries: the first candidate the file's vouchers do not use, M when they use them all."""
  used = {js_trim(series).upper() for series in series_in_file}
  return next((candidate for candidate in _SERIES_CANDIDATES if candidate not in used), DEFAULT_OPENING_BALANCE_SERIES)


def default_import_opening_balances_on(*, has_opening_balances: bool, existing_ib_entry_count: int) -> bool:
  """defaultImportOpeningBalancesOn: off when the year has a posted IB, which a second one would double."""
  return has_opening_balances and existing_ib_entry_count == 0


def standing_opening_balance_voucher_count(vouchers: Sequence[Mapping[str, Any]], replacing_import_id: UUID | str | None) -> int:
  """standingOpeningBalanceVoucherCount: how many of the year's posted IB vouchers still stand when the import books. A
  replace first stornoes what the replaced import booked, its IB included; one booked by hand (`import_batch_id` None) or
  by another import counts."""
  if not replacing_import_id:
    return len(vouchers)
  return sum(voucher["import_batch_id"] is None or str(voucher["import_batch_id"]) != str(replacing_import_id) for voucher in vouchers)
