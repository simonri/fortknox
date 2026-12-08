"""One bank-line ingest pass (src/lib/transactions/ingest-matcher.ts).

Typed stub (RULINGS 1) of the IngestMatcher shape, copied by platform.api.09 for api.common.composition.ingest_matchers
before banking.api.18 ports the contract file (with the runner); that chunk fills this module and closes the stubs row.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal


@dataclass(frozen=True, slots=True)
class IngestMatcher:
  id: str
  order: int
  """Run order: lower first; the list is written in it."""
  module: str
  """The lib/modules id of the block that owns the pass (Accounted's module ids, verbatim)."""
  direction: Literal["income", "expense"]
  on_reread: bool
  match: Callable[..., Awaitable[Any]]
  """match(batch, state, row) -> MatchOutcome."""
  prepare: Callable[..., Awaitable[Any]] | None = None
  """prepare(batch) -> the pass's state, read once per batch."""
  finish: Callable[..., None] | None = None
  """finish(batch, state, inbound_ids)."""
