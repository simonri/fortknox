"""What a reversal does to the business records outside the ledger (src/lib/bookkeeping/reversal-hooks.ts).

The contract, copied by platform.api.09 because api.common.composition.reversal_hooks implements it before
bookkeeping.api.15 ports this file; select_reversal_hooks and select_correction_reversal_hooks ported early by
bookkeeping.delta.20, whose reverse_entry runs REVERSAL_HOOKS through them.
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from api.bookkeeping.service import ReversalHookMissingError

REVERSAL_MIRROR_REQUIRED: tuple[str, ...] = (
  "invoice_paid",
  "invoice_cash_payment",
  "supplier_invoice_paid",
  "supplier_invoice_cash_payment",
  "rot_rut_reclaim",
  "rot_rut_reclassification",
  "collection_settlement",
  "customer_loss",
  "counterparty_setoff",
  "system",
  "supplier_invoice_registered",
  "invoice_created",
  "salary_payment",
  "expense_claim",
)
"""The source types whose verifikat's reversal must reach the record outside the ledger; reverseEntry refuses one no
hook covers (ReversalHookMissingError)."""


@dataclass(frozen=True, slots=True)
class ReversalHookContext:
  session: Any
  company_id: str
  user_id: str
  entry: Mapping[str, Any]
  """The verifikat being reversed."""
  leave_collected_payment_rows: bool = False
  """The collections rebook's storno: the collected payment rows are the rebook's to remove."""
  salary_run_correction: bool = False
  """A storno of Korrigera lönekörning."""
  expense_claim_removal: bool = False
  """The storno of Ta bort on an expense claim."""
  corrected_original: Mapping[str, Any] | None = None
  """For the storno of a correction: the corrected verifikat's {id, source_type, source_id}."""
  storno: Mapping[str, Any] | None = None
  """After the reversal: the storno's {id, entry_date}."""


@dataclass(frozen=True, slots=True)
class ReversalHook:
  id: str
  module: str
  """The lib/modules id of the block that owns the leaf the hook calls (Accounted's module ids, verbatim)."""
  source_types: Sequence[str]
  follows_correction: bool = False
  before_reversal: Callable[[ReversalHookContext], Awaitable[None]] | None = None
  """Refuses before a voucher number is spent."""
  after_reversal: Callable[[ReversalHookContext], Awaitable[None]] | None = None


def select_reversal_hooks(all_hooks: Sequence[ReversalHook], source_type: str | None) -> list[ReversalHook]:
  """The hooks a reversal of a verifikat of `source_type` runs, in registry order. A source type whose reversal must
  reach a record outside the ledger (REVERSAL_MIRROR_REQUIRED) with no hook registered is refused before anything is
  written (ReversalHookMissingError)."""
  if not source_type:
    return []
  selected = [hook for hook in all_hooks if source_type in hook.source_types]
  if not selected and source_type in REVERSAL_MIRROR_REQUIRED:
    raise ReversalHookMissingError(source_type)
  return selected


def select_correction_reversal_hooks(all_hooks: Sequence[ReversalHook], corrected_source_type: str | None) -> list[ReversalHook]:
  """For the storno of a correction: the hooks that follow a correction (follows_correction) of the corrected
  verifikat's source type; none is required."""
  if not corrected_source_type:
    return []
  return [hook for hook in all_hooks if hook.follows_correction and corrected_source_type in hook.source_types]
