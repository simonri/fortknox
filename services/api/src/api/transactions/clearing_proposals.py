"""The bank rows' clearing proposers (src/lib/transactions/clearing-proposals.ts).

Typed stub (RULINGS 1) of the ClearingProposer shape, copied by platform.api.09 for
api.common.composition.clearing_proposals before banking.api.18 ports the contract file; that chunk fills this module and
closes the stubs row.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class ClearingProposer:
  id: str
  """Stable, kebab-case: the log line names it."""
  module: str
  """The lib/modules id of the block that owns it (Accounted's module ids, verbatim)."""
  propose: Callable[..., Awaitable[Any]]
  """propose(session, company_id, asked, bank) -> proposals per asked row; may raise, the others go on."""
