"""Reconciliation sign-offs (port of src/lib/reports/reconciliation-signoffs.ts): the ledger's question to the bank side, "who signed
off each account, and through which date?".

The report data status reads how far the bank accounts are signed off; the bokslutsbilagor print each account's sign-off. This file
is the ledger's side of the contract and imports nothing of api.reconciliation at runtime; the implementation is wired in
api.common.composition.reconciliation_signoffs.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class ReconciliationSignoffs:
  module: str
  """The lib/modules id of the block that answers (Accounted's module ids, verbatim)."""
  latest: Callable[[AsyncSession, UUID | str], Awaitable[dict[str, dict[str, Any]]]]
  """The latest active sign-off per account key, one read for the whole company. Raises on a failed read."""
  from_row: Callable[[dict[str, Any]], dict[str, Any]]
  """An account_reconciliations row as a sign-off (api.reconciliation.schemas.ReconciliationSignoff), amounts rounded to the öre."""
  bank_account_key: Callable[[str], str]
  """The account key a cash account's sign-offs are filed under."""
