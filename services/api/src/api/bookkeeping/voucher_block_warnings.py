"""The voucher guard's plug-in point for a block's warning about a posting (src/lib/bookkeeping/voucher-block-warnings.ts).

Typed stub (RULINGS 1), copied by platform.api.09 because api.common.composition.voucher_block_warnings implements it
before bookkeeping.api.16 ports the contract file; that chunk fills this module and closes the stubs row.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class VoucherBlockWarning:
  id: str
  module: str
  """The lib/modules id of the block that answers (Accounted's module ids, verbatim)."""
  warn: Callable[..., Awaitable[Any]]
  """warn(session, company_id, input) -> a warning, or None."""
