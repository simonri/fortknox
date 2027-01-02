"""The verifikat approving a staged proposal would post, worked out now with the code the approval posts through, and nothing written (ports of
src/lib/pending-operations/approval-verifikat.ts and built-at-approval.ts).

For a proposal whose rows are built at the click (verifikat_built_at_approval): a supplier invoice from the inbox runs the approval's own
conversion as a dry run, which builds the registration verifikat over the invoice the approval would insert. A refusal is the approval's own.

Worked out when asked, never stored on the proposal: the company's settings, the supplier, its momskoder and the fiscal years may change between
the staging and the click, and the approval reads them at the click.
"""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.service import is_bookkeeping_error
from api.common.error_messages import get_error_message
from api.common.structured_errors import get_error_entry
from api.currency.currency_utils import is_ledger_currency
from api.invoices.register_booked_invoice_mode import is_register_booked_invoice_params
from api.operations.inbox_convert import convert_inbox_item_to_supplier_invoice, staged_conversion
from api.operations.types import OperationContext, OperationOutcome


def verifikat_built_at_approval(operation_type: str, params: Mapping[str, Any] | None) -> bool:
  """True for a proposal whose verifikat rows are built at the click, not staged. A registration of an already-booked invoice posts nothing:
  its own sentence says so."""
  return operation_type == "create_supplier_invoice_from_inbox" and not is_register_booked_invoice_params(params)


def _refused(code: str, refusal: OperationOutcome | None = None) -> dict[str, Any]:
  """A refusal in both languages, as the approval would say it."""
  # A bookkeeping error (an account the chart refuses) reaches the person as the engine's own refusal.
  thrown: Any = refusal.error if refusal and is_bookkeeping_error(refusal.error) else None
  entry = get_error_entry(code)
  said = thrown or {
    "error": {
      "code": code,
      "message": (refusal and refusal.message_sv) or (entry.message_sv if entry else code),
      "message_en": (refusal and refusal.message_en) or (entry.message_en if entry else None),
      "details": refusal.details if refusal else None,
    }
  }
  return {
    "posts": "refused",
    "code": thrown.code if thrown else code,
    "message_sv": get_error_message(said, locale="sv"),
    "message_en": get_error_message(said, locale="en"),
  }


async def approval_verifikat(ctx: OperationContext, params: Mapping[str, Any]) -> dict[str, Any]:
  """What approving the staged supplier invoice from the inbox would post now: its registration verifikat (`{posts: 'verifikat', verifikat}`,
  the rows in kronor as the engine gets them), nothing (kontantmetoden, deferred booking), rows known only at the click (a rate the approval
  fetches), or the approval's refusal. `params` are the proposal's staged params."""
  staged = staged_conversion(params)
  if not staged.ok or staged.inbox_item_id is None or staged.body is None:
    return _refused(staged.code or "SI_CREATE_INVALID_INPUT")
  # Staged in another currency without a rate: the approval asks Riksbanken for it and keeps the answer in the shared rate cache. A preview
  # that did the same would write, and call Riksbanken on a hover.
  if not is_ledger_currency(staged.body.currency) and staged.body.exchange_rate is None:
    return {"posts": "at_approval"}
  outcome = await convert_inbox_item_to_supplier_invoice(
    ctx, staged.inbox_item_id, staged.body, dry_run=True, approved_total=staged.approved_total, with_verifikat=True
  )
  if not outcome.ok:
    return _refused(outcome.code or "UNKNOWN_ERROR", outcome)
  if not outcome.dry_run:
    raise RuntimeError("the conversion answered a commit to a dry run")
  verifikat = (outcome.preview or {}).get("verifikat")
  return {"posts": "verifikat", "verifikat": [verifikat]} if verifikat else {"posts": "nothing"}
