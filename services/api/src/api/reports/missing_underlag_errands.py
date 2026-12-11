"""The reports' plug-in point for what a verifikat without underlag needs next (src/lib/reports/missing-underlag-errands.ts).

Typed stub (RULINGS 1), copied by platform.api.09 because api.common.composition.missing_underlag_errands implements it
before reports.api.14 ports the contract file; that chunk fills this module and closes the stubs row.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class MissingUnderlagErrands:
  module: str
  """The lib/modules id of the block that answers (Accounted's module ids, verbatim)."""
  max_rows: int
  """The most rows the answer classifies in one call."""
  kinds: Callable[..., Awaitable[Any]]
  """kinds(session, company_id, rows) -> journal entry id -> next step kind."""
