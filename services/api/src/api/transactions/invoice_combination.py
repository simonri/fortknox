"""One bank row that settles several open invoices of ONE counterparty (port of src/lib/transactions/invoice-combination.ts,
banking.api.18): two supplier invoices from the same supplier paid with one internet-bank payment (PH 192), or a customer
paying two of its invoices in one transfer.

The 1:1 matchers stay silent on such a row: no single invoice has its amount. The candidate here is the exact subset:
2..COMBINATION_MAX_SIZE open invoices of one counterparty whose remainders add up to the row to the öre, each with the row's
date inside its payment window. It is proposed only when it is the ONLY explanation of that shape:

  - a single open invoice with the row's amount means the row is the 1:1 path's (or nobody's), never a set;
  - a second subset (same counterparty or another one, any size) that also fits makes the amount ambiguous, and nothing is
    proposed;
  - a counterparty with more than COMBINATION_MAX_CANDIDATES eligible invoices makes a chance sum too likely, and a search
    past COMBINATION_NODE_BUDGET steps cannot rule a second set out, so nothing is proposed either;
  - two bank rows whose sets share an invoice cancel each other out (match_rows_to_invoice_combinations): the amount cannot
    say which row paid.

The refusals are what keeps a proposal right; widening them is a precision decision, not a tuning knob.

SEK only: the allocation the dialog books is in the row's currency, and a remainder in another currency has no stored rate
that makes it comparable here (same refusal as the ROT/RUT set).

Pure: the worklist computes it at read time over the open pool (no hint column, so nothing goes stale when an invoice is
settled elsewhere, #1259).
"""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from api.common.dates import add_days_iso
from api.currency.currency_utils import is_ledger_currency
from api.transactions.external_id import amount_to_ore

COMBINATION_MAX_SIZE = 4
"""Largest set proposed. A payment for several invoices of one counterparty usually covers 2 or 3."""

COMBINATION_MAX_CANDIDATES = 8
"""Eligible invoices per counterparty above which nothing is proposed. Every true case measured had at most 3; with more, a
sum of whole-krona invoices that happens to equal an unrelated row becomes likely."""

COMBINATION_NODE_BUDGET = 20_000
"""Search steps per bank row before the answer counts as undecidable."""

_DAYS_BEFORE_INVOICE = 5
"""Days before the invoice date a payment may fall (a payment booked the day before the invoice is dated)."""
_DAYS_AFTER_DUE = 45
"""Days after the due date a payment may fall. Wider than the 1:1 amount+date pass (5 days): two invoices paid together are
often two late ones."""
_ASSUMED_TERMS_DAYS = 30
"""Window ends assumed when one of the two dates is missing (typical 30-day terms)."""


@dataclass(frozen=True, kw_only=True)
class CombinationInvoice:
  """An open invoice; a caller that needs more on the answer subclasses it."""

  id: str
  counterparty_id: str | None
  """customer_id or supplier_id: a set never mixes counterparties. None never takes part."""
  remaining: Decimal
  """What the invoice still owes, in its own currency."""
  invoice_date: str | None
  due_date: str | None
  currency: str | None = None


@dataclass(frozen=True, kw_only=True)
class CombinationRow:
  id: str
  amount: Decimal
  """Signed: negative pays supplier invoices, positive receives customer invoices."""
  date: str
  """YYYY-MM-DD"""
  currency: str | None = None


@dataclass(frozen=True)
class InvoiceCombination[T: CombinationInvoice]:
  counterparty_id: str
  invoices: list[T]
  """The invoices the row settles, oldest due date first (the order the batch dialog lists them)."""
  total: Decimal
  """Their remainders together: equals the row to the öre."""


def _to_ore(amount: Decimal) -> int:
  return int(amount_to_ore(amount))


def in_combination_window(row_date: str, *, invoice_date: str | None, due_date: str | None) -> bool:
  """Whether a payment dated `row_date` can be the one that settles the invoice: from five days before its invoice date to
  45 days after its due date. An invoice with neither date never takes part."""
  if invoice_date:
    start = add_days_iso(invoice_date, -_DAYS_BEFORE_INVOICE)
    end = add_days_iso(due_date, _DAYS_AFTER_DUE) if due_date else add_days_iso(invoice_date, _ASSUMED_TERMS_DAYS + _DAYS_AFTER_DUE)
  elif due_date:
    start = add_days_iso(due_date, -(_ASSUMED_TERMS_DAYS + _DAYS_BEFORE_INVOICE))
    end = add_days_iso(due_date, _DAYS_AFTER_DUE)
  else:
    return False
  return start <= row_date <= end


class _Undecidable(Exception):
  """A second set fits, or the search ran past its budget: nothing is proposed."""


class _Search[T: CombinationInvoice]:
  """The sets that add up to `target`, over every counterparty of one bank row."""

  def __init__(self, target: int, max_size: int, budget: int) -> None:
    self.target = target
    self.max_size = max_size
    self.budget = budget
    self.nodes = 0
    self.solution: list[T] | None = None

  def run(self, group: Sequence[tuple[int, T]]) -> None:
    # Largest first, so the suffix sums prune whole branches.
    entries = sorted(group, key=lambda entry: (-entry[0], entry[1].id))
    suffix = [0] * (len(entries) + 1)
    for i in range(len(entries) - 1, -1, -1):
      suffix[i] = suffix[i + 1] + entries[i][0]
    self._walk(entries, suffix, 0, self.target, [])

  def _walk(self, entries: list[tuple[int, T]], suffix: list[int], start: int, remaining: int, chosen: list[T]) -> None:
    for i in range(start, len(entries)):
      self.nodes += 1
      if self.nodes > self.budget:
        raise _Undecidable
      ore, invoice = entries[i]
      # Even everything from here on cannot reach what is left.
      if suffix[i] < remaining:
        return
      # Nor can the slots left, each at most this (largest remaining) amount.
      if (self.max_size - len(chosen)) * ore < remaining:
        return
      if ore > remaining:
        continue
      members = [*chosen, invoice]
      if ore == remaining:
        if len(members) >= 2:
          if self.solution is not None:
            raise _Undecidable
          self.solution = members
      elif len(members) < self.max_size:
        self._walk(entries, suffix, i + 1, remaining - ore, members)


def find_invoice_combination[T: CombinationInvoice](
  row: CombinationRow,
  invoices: Sequence[T],
  *,
  max_size: int = COMBINATION_MAX_SIZE,
  max_candidates: int = COMBINATION_MAX_CANDIDATES,
  node_budget: int = COMBINATION_NODE_BUDGET,
) -> InvoiceCombination[T] | None:
  """The one set of 2..max_size open invoices of one counterparty that adds up to the bank row, or None (none, a single
  invoice fits, more than one set fits, or the search could not rule a second set out). The caller passes the pool of the
  row's direction: supplier invoices for a payment, customer invoices for a receipt."""
  if not is_ledger_currency(row.currency):
    return None
  target = _to_ore(abs(row.amount))
  if target <= 0:
    return None

  groups: dict[str, list[tuple[int, T]]] = {}
  for invoice in invoices:
    if not invoice.counterparty_id or not is_ledger_currency(invoice.currency):
      continue
    ore = _to_ore(invoice.remaining)
    if ore <= 0 or ore > target:
      continue
    if not in_combination_window(row.date, invoice_date=invoice.invoice_date, due_date=invoice.due_date):
      continue
    # One invoice explains the row on its own: the 1:1 matcher's row (or an ambiguous one), never a set.
    if ore == target:
      return None
    groups.setdefault(invoice.counterparty_id, []).append((ore, invoice))

  search = _Search[T](target, max(2, max_size), max(1, node_budget))
  try:
    for group in groups.values():
      # Alone, or together owing less than the row: no set here, however many.
      if len(group) < 2 or sum(ore for ore, _ in group) < target:
        continue
      # Too many: a sum that fits by chance gets likely, and every true case measured had at most three.
      if len(group) > max(2, max_candidates):
        return None
      search.run(group)
  except _Undecidable:
    return None

  if search.solution is None:
    return None
  members = sorted(search.solution, key=lambda invoice: (invoice.due_date if invoice.due_date is not None else "9999-12-31", invoice.id))
  # The remainders of a solution add up to the target exactly.
  return InvoiceCombination(str(members[0].counterparty_id), members, Decimal(target) / 100)


def match_rows_to_invoice_combinations[C: CombinationInvoice, S: CombinationInvoice](
  rows: Sequence[CombinationRow], *, customer: Sequence[C], supplier: Sequence[S]
) -> dict[str, InvoiceCombination[C] | InvoiceCombination[S]]:
  """Pair bank rows with the invoice set each one settles, by row id: payments against the supplier pool, receipts against
  the customer pool. A set that two rows both claim (an invoice in each) is proposed for neither: the amount alone cannot say
  which row paid it, and a duplicate import looks exactly like that. The caller passes only rows that are still unbooked and
  carry no other suggestion, and leaves out of the pools the invoices another suggestion is about to settle."""
  out: dict[str, InvoiceCombination[C] | InvoiceCombination[S]] = {}
  claims: dict[str, list[str]] = {}
  for row in rows:
    match: InvoiceCombination[C] | InvoiceCombination[S] | None = None
    if row.amount > 0:
      match = find_invoice_combination(row, customer)
    elif row.amount < 0:
      match = find_invoice_combination(row, supplier)
    if match is None:
      continue
    out[row.id] = match
    for invoice in match.invoices:
      claims.setdefault(invoice.id, []).append(row.id)
  for claimants in claims.values():
    if len(claimants) > 1:
      for row_id in claimants:
        out.pop(row_id, None)
  return out
