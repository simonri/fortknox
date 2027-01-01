"""Approval-authority limit: what an API key may commit without a person (port of src/lib/pending-operations/unattended-limit.ts).

Not a write limit: over the ceiling the operation stays staged and a person approves it in /pending, so nothing is destroyed, no voucher
number is burned and no gap appears (BFL 5 kap. 7 §). It caps what a looping, mis-prompted or prompt-injected agent can do. It is no
security boundary, since one large entry split into small ones passes, which is itself a violation (one affärshändelse is one verifikat,
BFL 5 kap. 6 §): the refusal's remediation tells the agent not to split before it tells it anything else.
"""

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final

from api.bookkeeping.line_balance import line_balance
from api.common.js_json import js_to_number
from api.money import from_double, to_double

# Every operation type that posts money, with the preview_data fields carrying the amount it will post, first readable one wins; a dotted
# path reads a nested field. The staged preview carries it because it is the number the approver is shown.
#
# Absent on purpose: reconciliation_match carries pair_count, a count and not an amount, and the types that attach documents or edit
# registers post nothing. Anything not listed cannot be priced and FAILS OPEN: the control only ever narrows what a key does, and any
# verifikat it posts still meets the engine's own check (api.bookkeeping.unattended_ceiling).
_PRICEABLE_OPERATIONS: Final[Mapping[str, tuple[str, ...]]] = {
  "create_voucher": ("total_debit",),
  "categorize_transaction": ("amount",),
  "create_supplier_invoice_from_inbox": ("total",),
  "link_transaction_journal_entry": ("transaction_amount",),
  "bulk_book_transactions": ("tx_sum",),
  "link_supplier_invoice_voucher": ("payment_amount",),
  "mark_invoice_paid": ("total",),
  "book_invoice": ("journal_entry.total_debit",),
  "bulk_book_invoices": ("total_debit",),
  "book_supplier_invoice": ("journal_entry.total_debit",),
  "create_supplier_payment_batch": ("total_amount",),
  "create_expense_claim": ("amount_sek",),
  "record_expense_payout": ("total_sek",),
  "match_expense_payout": ("total_sek",),
  "redate_entry": ("total_debit",),
  "correct_entry_lines_inline": ("changed_amount_sek",),
  "book_vat_settlement": ("journal_entry.total_debit",),
  "send_invoice_peppol": ("invoice.total",),
  "set_opening_balances_manual": ("journal_entry.total_debit",),
  "correct_opening_balances": ("journal_entry.total_debit",),
  # The same inline rättelse as correct_entry_lines_inline, priced on the same basis (both sides counted).
  "split_opening_balances_per_project": ("changed_amount_sek",),
  "book_pos_sales_day": ("journal_entry.total_debit",),
  "book_webshop_order": ("journal_entry.total_debit",),
  # Attest posts nothing but releases the invoice for payment. total_sek is its total in SEK; operations staged before it carry only total.
  "approve_supplier_invoice": ("total_sek", "total"),
  "book_webshop_day": ("journal_entry.total_debit",),
}


def _read_amount(record: Mapping[str, Any], path: str) -> Decimal | None:
  """The magnitude of one preview field, or None when it is missing or not a number."""
  raw: Any = record
  for key in path.split("."):
    raw = raw.get(key) if isinstance(raw, Mapping) else None
  if raw is None:
    return None
  # jsonb numerics can arrive as strings.
  if isinstance(raw, bool):
    raw = int(raw)
  parsed = js_to_number(raw) if isinstance(raw, str) else to_double(raw) if isinstance(raw, int | float | Decimal) else math.nan
  return from_double(abs(parsed)) if math.isfinite(parsed) else None


def _lines_debit_side(lines: Any) -> Decimal | None:
  """The debit side of a preview's lines ({debit, credit} each) as the verifikat stores them, or None without a readable debit."""
  if not isinstance(lines, list):
    return None
  debits = [line.get("debit") for line in lines if isinstance(line, Mapping)]
  total = line_balance(
    [{"debit_amount": debit if isinstance(debit, int | float | Decimal | str) and not isinstance(debit, bool) else 0} for debit in debits]
  ).total_debit
  return total if total > 0 else None


def _batch_allocation_price(record: Mapping[str, Any]) -> Decimal | None:
  """match_batch_allocate posts one samlingsverifikation: the price is its debit side, as the engine prices any verifikat (the invoices, a
  fee, a supplier debt row, a kursdifferens, öresavrundning and a kontantmetoden invoice's moms all count). The two sums the lines are
  built from are the floor, and the whole price of a row staged without lines."""
  amounts = (_lines_debit_side(record.get("expected_lines")), _read_amount(record, "total_allocated"), _read_amount(record, "transaction_amount"))
  return max((amount for amount in amounts if amount is not None), default=None)


# The types priced by a function of the whole preview, where no single field carries the amount that posts.
_PRICED_BY_PREVIEW: Final[Mapping[str, Callable[[Mapping[str, Any]], Decimal | None]]] = {"match_batch_allocate": _batch_allocation_price}


def price_operation(operation_type: str, preview_data: Any) -> Decimal | None:
  """priceOperation: the SEK amount the operation would post, or None when it cannot be priced before dispatch. None always means "do not
  enforce"."""
  if not isinstance(preview_data, Mapping):
    return None
  by_preview = _PRICED_BY_PREVIEW.get(operation_type)
  if by_preview is not None:
    return by_preview(preview_data)
  amounts = (_read_amount(preview_data, path) for path in _PRICEABLE_OPERATIONS.get(operation_type, ()))
  return next((amount for amount in amounts if amount is not None), None)


def _positive(limit: Any) -> Decimal | None:
  if isinstance(limit, bool) or not isinstance(limit, int | float | Decimal) or not math.isfinite(to_double(limit)) or limit <= 0:
    return None
  return limit if isinstance(limit, Decimal) else from_double(to_double(limit))


def unattended_ceiling(actor_type: str | None, limit: Any) -> Decimal | None:
  """unattendedCeiling: the ceiling that binds this actor, its positive limit when it is a key credential (api_key; mcp_oauth: an OAuth
  access token is itself a minted key; service_account), else None: do not enforce. So it never touches a person, a cron or an approval in
  the app. Every check of the ceiling starts here."""
  return _positive(limit) if actor_type in ("api_key", "mcp_oauth", "service_account") else None


@dataclass(frozen=True, slots=True)
class UnattendedVerdict:
  exceeded: bool
  attempted: Decimal | None
  limit: Decimal | None


def exceeds_unattended_limit(*, actor_type: str | None, limit: Any, operation_type: str, preview_data: Any) -> UnattendedVerdict:
  """exceedsUnattendedLimit: whether this commit needs a person first. No limit, no price and no key credential all answer no."""
  ceiling = unattended_ceiling(actor_type, limit)
  if ceiling is None:
    return UnattendedVerdict(False, None, _positive(limit))
  attempted = price_operation(operation_type, preview_data)
  return UnattendedVerdict(attempted is not None and attempted > ceiling, attempted, ceiling)
