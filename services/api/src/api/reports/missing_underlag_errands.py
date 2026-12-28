"""Missing-underlag errands (port of src/lib/reports/missing-underlag-errands.ts): the ledger's question to the inbox, "what does each
verifikat without underlag need next?".

This file is the ledger's side of the contract and imports nothing of the inbox at runtime; the implementation is wired in
api.common.composition.missing_underlag_errands.
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
  from api.expenses.receipt_hunt.agent_worklist import NextStepKind


@dataclass(frozen=True, slots=True)
class MissingUnderlagErrands:
  module: str
  """The lib/modules id of the block that answers (Accounted's module ids, verbatim)."""
  max_rows: int
  """The most rows to classify in one question: the receipt hunt's own window. Each read of verifikat_without_documents computes
  the whole set, so a caller pages up to this many rows and no further."""
  kinds: "Callable[[AsyncSession, UUID | str, Sequence[Mapping[str, Any]]], Awaitable[dict[str, NextStepKind]]]"
  """The errand of each verifikat_without_documents row, by journal_entry_id. Raises on a failed read: never an errand that was not
  read."""
