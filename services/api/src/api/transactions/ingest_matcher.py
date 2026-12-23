"""One bank-line ingest pass and the run over them (port of src/lib/transactions/ingest-matcher.ts).

ingest_transactions runs the matchers of api.common.composition.ingest_matchers on every new row, in their order, until one
explains it; an Open Payments re-read whose matching keys changed gets the ones that take a re-read. Each matcher lives with
the block that owns it and reaches the batch only through IngestBatch: its claims (no two rows are offered the same thing),
its pools and its result.
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.common.shared_types import IngestResult
from api.companies.modules.manifest import ModuleId
from api.money import to_double

type MatchOutcome = Literal["explained", "hinted", "none"]
"""explained: the pass settled or hinted the row and the later passes are skipped. hinted: a weak hint, they still run."""

type PassOutcome = Literal["explained", "hinted", "failed"]
"""How one pass ended for one row, as the per-pass log line counts it."""

type IngestClaimKind = Literal["customer_invoice", "supplier_invoice", "payment_order", "rot_rut_request"]


class IngestClaims:
  """What a batch has claimed, so no two rows are offered the same thing."""

  def __init__(self) -> None:
    self._sets: dict[IngestClaimKind, set[str]] = {"customer_invoice": set(), "supplier_invoice": set(), "payment_order": set(), "rot_rut_request": set()}

  def has(self, kind: IngestClaimKind, id_: Any) -> bool:
    return str(id_) in self._sets[kind]

  def add(self, kind: IngestClaimKind, id_: Any) -> None:
    self._sets[kind].add(str(id_))

  def ids(self, kind: IngestClaimKind) -> set[str]:
    """The live set, for the split's excludeInvoiceIds."""
    return self._sets[kind]


@dataclass(slots=True)
class IngestPools:
  """The pools the split and the matchers share for one batch."""

  customer_invoices: Callable[[], Awaitable[Mapping[str, Any]]]
  """The open customer invoices (InvoiceMatchPool), read on first use and kept for the batch. A failed read raises and is not
  kept: the next caller reads again."""
  supplier_invoices: list[dict[str, Any]]
  """The open supplier invoices the batch has not settled yet: replaced, never mutated, when a row settles one."""

  def drain_supplier_invoice(self, invoice_id: Any) -> None:
    self.supplier_invoices = [inv for inv in self.supplier_invoices if str(inv["id"]) != str(invoice_id)]


INGEST_POOL_OWNERS: Mapping[Literal["customer_invoices", "supplier_invoices"], ModuleId] = {
  "customer_invoices": "invoicing",
  "supplier_invoices": "supplier-invoices",
}
"""The module that owns each pool: a pool whose package is off is never read (api.transactions.ingest_package_gate)."""


@dataclass(slots=True, eq=False, weakref_slot=True)
class IngestBatch:
  """One ingest_transactions call, as the matchers see it."""

  session: AsyncSession
  company_id: UUID | str
  user_id: UUID | str
  options: Mapping[str, Any]
  log: Any
  result: IngestResult
  """A matcher counts what it explains in auto_matched_invoices."""
  claims: IngestClaims
  pools: IngestPools
  update_transaction: Callable[[str, Mapping[str, Any]], Awaitable[Mapping[str, Any] | None]]
  """update_transaction(transaction_id, values) -> the refusal ({message, code, ...}) of a write the database refused, or None."""
  log_match: Callable[[str, str, Mapping[str, Any]], Awaitable[None]]
  """log_match(transaction_id, action, opts): the payment match audit trail, as the batch's user. Never raises."""


@dataclass(frozen=True, slots=True)
class IngestRow:
  tx: Mapping[str, Any]
  """The stored row."""
  raw: Mapping[str, Any]
  """The bank's raw row."""
  reread: bool
  """An Open Payments re-read of a stored, still-open row whose reference, end-to-end id or counterparty changed. A hint the
  row carries stands unless the matcher finds a stronger one."""


@dataclass(frozen=True, slots=True)
class IngestMatcher:
  id: str
  """Stable, kebab-case: the per-pass log line and the order test name it."""
  order: int
  """Run order: lower first."""
  module: ModuleId
  """The lib/modules id of the block that owns the pass (Accounted's module ids, verbatim)."""
  direction: Literal["income", "expense"]
  """income sees rows with amount > 0, expense rows with amount < 0; a zero row sees none."""
  on_reread: bool
  """Whether a re-read row gets this pass (new rows always do)."""
  match: Callable[[IngestBatch, Any, IngestRow], Awaitable[MatchOutcome]]
  """match(batch, state, row). May raise: the run counts it as failed and goes on to the next matcher."""
  prepare: Callable[[IngestBatch], Awaitable[Any]] | None = None
  """prepare(batch) -> the pass's state, read once per batch before the first row, never for a raw insert. Never raises."""
  finish: Callable[[IngestBatch, Any, list[str]], None] | None = None
  """finish(batch, state, inbound_ids), after the last row of every batch, a raw insert included (state None)."""


class IngestMatcherRun:
  def __init__(self, matchers: Sequence[IngestMatcher], batch: IngestBatch, tally: Callable[[str, PassOutcome], None]) -> None:
    self._ordered = sorted(matchers, key=lambda m: m.order)
    self._batch = batch
    self._tally = tally
    self._states: dict[str, Any] = {}

  async def prepare(self) -> None:
    """Every matcher's prepare, in order."""
    for matcher in self._ordered:
      if matcher.prepare is not None:
        self._states[matcher.id] = await matcher.prepare(self._batch)

  async def match(self, row: IngestRow) -> bool:
    """The matchers that apply to the row, in order, until one explains it. True when one did."""
    amount = to_double(row.tx["amount"])
    for matcher in self._ordered:
      if row.reread and not matcher.on_reread:
        continue
      if not (amount > 0 if matcher.direction == "income" else amount < 0):
        continue
      try:
        async with self._batch.session.begin_nested():
          outcome = await matcher.match(self._batch, self._states.get(matcher.id), row)
      except PortStub:
        raise
      except Exception:
        # Non-critical: the next matcher still runs.
        self._tally(matcher.id, "failed")
        continue
      if outcome == "none":
        continue
      self._tally(matcher.id, outcome)
      if outcome == "explained":
        return True
    return False

  def finish(self, inbound_ids: list[str]) -> None:
    """Every matcher's finish, in order."""
    for matcher in self._ordered:
      if matcher.finish is not None:
        matcher.finish(self._batch, self._states.get(matcher.id), inbound_ids)
