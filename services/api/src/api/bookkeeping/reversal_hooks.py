"""What a reversal does to the business records outside the ledger (src/lib/bookkeeping/reversal-hooks.ts).

Typed stub (RULINGS 1) of the contract, copied by platform.api.09 because api.common.composition.reversal_hooks implements
it before bookkeeping.api.15 ports the contract file: the hook and context shapes, and REVERSAL_MIRROR_REQUIRED at
f55bc8614. That chunk fills this module (select_reversal_hooks, select_correction_reversal_hooks, and reverseEntry's
use of REVERSAL_HOOKS in api.bookkeeping.engine, which still calls the rot-rut reclaim sync inline) and closes the
stubs rows.
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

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


def select_correction_reversal_hooks(all_hooks: Sequence[ReversalHook], corrected_source_type: str | None) -> list[ReversalHook]:
  """reversal-hooks.ts selectCorrectionReversalHooks at f55bc8614. Stub (PLAN 4.10)."""
  from api.common.port_stub import PortStub

  raise PortStub("src/lib/bookkeeping/reversal-hooks.ts:selectCorrectionReversalHooks")
