"""The receipt follows its invoice (port of src/lib/operations/inbox-companion.ts, ported early by agent.api.12): when the invoice of a pair
(an invoice and the receipt it came with as one purchase, api.documents.inkorg_pairs) has been booked, the receipt ends up as an underlag of
that same booking, so the purchase is booked once and the receipt never asks to be booked again.

Nothing is booked here and no verifikat changes. Where the invoice's booking landed decides where the receipt goes, through the doors that
already link underlag to a booked purchase:
- the invoice was paired with a bank row that is now booked: the receipt is matched to the same row, which completes it on the row's verifikat
  (api.documents.inbox_match);
- the invoice became a supplier invoice settled by exactly one bank row: the same, on the payment's verifikat;
- the invoice was booked on a verifikat of its own with no bank row (an utlägg, the owner's own money), stamped or because that verifikat holds
  its document: the receipt's document is linked to that verifikat and the receipt stamped with it (complete_inbox_item_on_entry).
Anything else waits, and the receipt stays in the inbox for a person.

The pair is read again here, never taken from the caller: the receipt must still be open and the two must still be one purchase by the same rule
the list applies, with the invoice read as it stood before its booking.

The server runs this itself, so a closed tab or another surface cannot leave the receipt behind: follow_paired_receipt for the doors that book
the invoice from the document, follow_receipts_of_supplier_invoice when a supplier invoice is settled against a bank row, and the shared
propagation (api.transactions.inbox_underlag) for an invoice matched to a bank row that is booked. Each is best effort and idempotent.

An outcome is the TS OperationOutcome as a dict. CompanionResult, its data: `{status: 'completed', journal_entry_id, transaction_id}`,
`{status: 'waiting', reason}` with nothing written, or `{status: 'already_done'}`."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import error_message
from api.common.logger import create_logger
from api.documents import repository
from api.documents.inbox_item_actions import Outcome, failed
from api.documents.inbox_item_state import is_inbox_item_unbooked
from api.documents.inbox_match import match_inbox_item_transaction
from api.documents.inkorg_pairs import PairBasis, pair_inbox_items
from api.documents.inkorg_pairs_read import PairableRow, read_delivery_siblings, read_pairable_item
from api.documents.operation_context import OperationContext
from api.transactions.inbox_underlag import complete_inbox_item_on_entry, locked_journal_entry_ids, resolve_booked_journal_entry_ids

type PairedReceiptFollow = dict[str, Any]
"""CompanionResult, `{status: 'no_receipt'}` or `{status: 'failed', code}`."""


def companion_context(session: AsyncSession, company_id: UUID | str, user_id: UUID | str) -> OperationContext:
  log = create_logger("operations/inbox-companion", {"companyId": str(company_id), "userId": str(user_id)})
  return OperationContext(session=session, company_id=UUID(str(company_id)), user_id=UUID(str(user_id)), log=log)


def _waiting(reason: str) -> Outcome:
  return {"ok": True, "data": {"status": "waiting", "reason": reason}}


def _completed(journal_entry_id: str, transaction_id: str | None) -> Outcome:
  return {"ok": True, "data": {"status": "completed", "journal_entry_id": journal_entry_id, "transaction_id": transaction_id}}


async def _read(ctx: OperationContext, sql: str, params: dict[str, Any], what: str) -> list[dict[str, Any]]:
  read = await repository.fetch(ctx.session, sql, {"c": ctx.company_id, **params})
  if read.error is not None:
    raise repository.RpcError(what + str(read.error.get("message")), str(read.error.get("code") or "P0001"))
  return read.rows


async def _entry_locked(ctx: OperationContext, journal_entry_id: str) -> bool:
  """A closed or locked period takes no document: refused before anything is written."""
  return journal_entry_id in await locked_journal_entry_ids(ctx.session, ctx.company_id, [journal_entry_id])


async def _follow_onto_row(ctx: OperationContext, open_: PairableRow, transaction_id: str) -> Outcome:
  """The open half follows the booked one onto its bank row: matched to it, completed on its verifikat."""
  journal_entry_id = (await resolve_booked_journal_entry_ids(ctx.session, ctx.company_id, [transaction_id])).get(transaction_id)
  if not journal_entry_id:
    return _waiting("invoice_not_booked")
  if await _entry_locked(ctx, journal_entry_id):
    return _waiting("entry_locked")
  matched = await match_inbox_item_transaction(ctx, str(open_["id"]), transaction_id)
  if not matched["ok"]:
    return matched
  # The match completes the receipt on the row's verifikat, best effort: say so only when it did.
  after = await read_pairable_item(ctx.session, ctx.company_id, str(open_["id"]))
  if after is None or str(after["created_journal_entry_id"]) != journal_entry_id:
    return _waiting("receipt_not_linked")
  return _completed(journal_entry_id, transaction_id)


async def _follow_pair(ctx: OperationContext, booked: PairableRow, open_: PairableRow, basis: PairBasis) -> Outcome:
  """Where the booked half's booking landed decides where the open half goes. Usually the invoice was booked and the receipt follows; the other
  way round too (a receipt booked while its invoice stayed in the inbox)."""
  if booked["matched_transaction_id"]:
    return await _follow_onto_row(ctx, open_, str(booked["matched_transaction_id"]))

  if booked["created_supplier_invoice_id"]:
    payments = await _read(
      ctx,
      "SELECT DISTINCT transaction_id FROM supplier_invoice_payments WHERE company_id = :c AND supplier_invoice_id = :s AND transaction_id IS NOT NULL",
      {"s": booked["created_supplier_invoice_id"]},
      "",
    )
    if len(payments) != 1:
      return _waiting("several_payments" if payments else "invoice_unpaid")
    return await _follow_onto_row(ctx, open_, str(payments[0]["transaction_id"]))

  # The same verifikat the list names (api.agent.inbox_pairings).
  held_by = booked["created_journal_entry_id"] or booked["document_journal_entry_id"]
  if not held_by:
    return _waiting("invoice_not_booked")
  journal_entry_id = str(held_by)
  if await _entry_locked(ctx, journal_entry_id):
    return _waiting("entry_locked")
  # A person booked the purchase with the receipt shown as part of it; the pairing rule is the evidence.
  link_basis = {"basis": "user_confirmed", "evidence": {"rule_id": f"inbox_receipt_pair:{basis}"}}
  linked = await complete_inbox_item_on_entry(ctx.session, ctx.company_id, open_, journal_entry_id, link_basis)
  return _completed(journal_entry_id, None) if linked == "completed" else _waiting("receipt_not_linked")


async def _follow_invoice_with_receipt(ctx: OperationContext, invoice_item_id: str, receipt_item_id: str) -> Outcome:
  invoice = await read_pairable_item(ctx.session, ctx.company_id, invoice_item_id)
  receipt = await read_pairable_item(ctx.session, ctx.company_id, receipt_item_id)
  if invoice is None or receipt is None:
    return {"ok": False, "code": "INBOX_ITEM_NOT_FOUND"}
  receipt_open = is_inbox_item_unbooked(receipt)  # type: ignore[arg-type]
  if not receipt_open and not is_inbox_item_unbooked(invoice):  # type: ignore[arg-type]
    return {"ok": True, "data": {"status": "already_done"}}
  # The receipt follows the invoice; a receipt booked first takes the open invoice along.
  booked, open_ = (invoice, receipt) if receipt_open else (receipt, invoice)

  # Still one purchase by the list's rule, the booked half read as it stood before its booking.
  siblings = await read_delivery_siblings(ctx.session, ctx.company_id, invoice)
  known = {str(item["id"]) for item in siblings["items"]}
  both = [*siblings["items"], *(one for one in (invoice, receipt) if str(one["id"]) not in known)]
  pairs = pair_inbox_items(both, {"arrival_ids": siblings["arrival_ids"], "assume_open": [booked["id"]]})
  pairing = pairs.get(str(receipt["id"]))
  if pairing is None or pairing["role"] != "receipt" or pairing["invoice_item_id"] != str(invoice["id"]):
    return {"ok": False, "code": "INBOX_COMPANION_NOT_PAIRED"}
  return await _follow_pair(ctx, booked, open_, pairing["basis"])


async def follow_invoice_with_receipt(ctx: OperationContext, invoice_item_id: str, receipt_item_id: str) -> Outcome:
  """Bring the receipt onto the booking of the invoice it came with, when that booking exists; or, when the receipt is the one booked and the
  invoice is still open, the invoice onto the receipt's booking. Either way one more underlag on a verifikat that books the purchase, never a
  booking of its own."""
  try:
    return await _follow_invoice_with_receipt(ctx, invoice_item_id, receipt_item_id)
  except Exception as err:
    return failed(err)


async def _follow_paired_receipt(ctx: OperationContext, booked_item_id: str) -> PairedReceiptFollow:
  booked = await read_pairable_item(ctx.session, ctx.company_id, booked_item_id)
  if booked is None:
    return {"status": "no_receipt"}
  siblings = await read_delivery_siblings(ctx.session, ctx.company_id, booked)
  if len(siblings["items"]) < 2:
    return {"status": "no_receipt"}
  pairs = pair_inbox_items(siblings["items"], {"arrival_ids": siblings["arrival_ids"], "assume_open": [booked["id"]]})
  pairing = pairs.get(str(booked["id"]))
  if pairing is None:
    return {"status": "no_receipt"}
  other_id = pairing["receipt_item_id"] if pairing["role"] == "invoice" else pairing["invoice_item_id"]
  open_ = next((item for item in siblings["items"] if str(item["id"]) == other_id), None)
  if open_ is None:
    return {"status": "no_receipt"}

  outcome = await _follow_pair(ctx, booked, open_, pairing["basis"])
  if not outcome["ok"]:
    ctx.log.warn(
      "inbox companion: the other half did not follow its booking",
      {"invoiceItemId": booked_item_id, "otherItemId": other_id, "code": outcome["code"]},
    )
    return {"status": "failed", "code": outcome["code"]}
  return outcome["data"]


async def follow_paired_receipt(ctx: OperationContext, booked_item_id: str) -> PairedReceiptFollow:
  """The item was just booked: bring the other half of its purchase (when it came with one, still open) onto that booking. The doors that book an
  item call this themselves, after their own writes. Never raises, never fails the door: the booking stands either way, a failure is logged and
  answered as such, and a half that waits stays in the inbox for the page or a person."""
  try:
    async with ctx.session.begin_nested():
      return await _follow_paired_receipt(ctx, booked_item_id)
  except Exception as err:
    ctx.log.warn("inbox companion: the receipt follow could not run", {"invoiceItemId": booked_item_id, "error": error_message(err)})
    return {"status": "failed", "code": "UNKNOWN_ERROR"}


async def follow_receipts_of_supplier_invoice(ctx: OperationContext, supplier_invoice_id: str) -> list[PairedReceiptFollow]:
  """A supplier invoice was settled against a bank row: the receipt of every inbox item it was registered from follows onto the payment's
  verifikat. Each item's follow never raises; a failed read of the items raises to the caller, the supplier_invoice.match_confirmed consumer, so
  the event bus logs it as an error."""
  items = await _read(
    ctx,
    "SELECT id FROM invoice_inbox_items WHERE company_id = :c AND created_supplier_invoice_id = CAST(CAST(:s AS text) AS uuid)",
    {"s": supplier_invoice_id},
    "inbox companion: the supplier invoice's inbox items could not be read: ",
  )
  return [await follow_paired_receipt(ctx, str(item["id"])) for item in items]
