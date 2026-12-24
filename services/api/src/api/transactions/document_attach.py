"""Pin a document (underlag) to a bank transaction, and take it off again (port of
src/lib/transactions/document-attach.ts). One implementation behind the dashboard route, the v1 operations and the MCP
approval of attach_document_to_transaction, so every door applies the same rules.

Attach:
- both rows must belong to the company;
- a pinned document that is already räkenskapsinformation (linked to a verifikat) is never replaced. When that
  verifikat is the row's own booking, another document is added to it as one more underlag and the pin stays
  (_attach_beside_pin); a pin on any other verifikat still needs a storno first;
- a document that is the underlag of ANOTHER verifikat is refused; the same verifikat (directly or through a
  bulk-book voucher link) is an idempotent re-attach;
- with check_fit, a document that plainly belongs to another purchase (api.documents.bank_match.fit) is refused,
  DOC_ROW_MISMATCH, unless the caller states a mismatch_reason (crm#1479, crm#1779);
- a document sits on one bank row at a time: attaching one that another row holds (that row's pin, or the row its
  inbox item is matched to) moves it here, and the other row lets go of both, so its booking never anchors a document
  that was moved away (crm#1950). A row a verifikat books never loses its document this way: the attach is refused like
  a document on another verifikat. Nor does a document leave its row for a verifikat in a closed or locked period;
- on a booked transaction the link propagates to document_attachments.journal_entry_id at once (BFL 5 kap 6 §),
  and a failed propagation is an error, never a silent success;
- the inbox item the document came from is marked matched, and completed against the anchoring verifikat when the
  transaction is already booked;
- replacing a document is logged as a rättelse (BFL 5 kap 5 §).

Detach:
- refused once the pinned document is linked to a verifikat (BFL 5 kap 6 §);
- the inbox back-link is released FIRST, then the pin is cleared with a compare-and-set, so a concurrent attach wins and
  a stale back-link can never re-anchor the detached document on the next booking.

A dry run reads and checks; it writes nothing. Its preview also carries both sides of the pairing (date, amount,
counterparty; file, vendor, amount), the rows the document would leave and any waiting proposal for it, for whoever
approves it.
"""

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, NamedTuple

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from api.audit.processing_history import AppendEventInput, append_processing_history_with_session
from api.bookkeeping.rows import pg_error_message, pg_row
from api.bookkeeping.service import link_basis_columns
from api.cash_accounts.manage import CashAccountOperationContext as OperationContext
from api.common.db_error import error_cause_tag
from api.common.errors import is_period_lock_refusal
from api.common.structured_errors import get_error_entry
from api.documents.bank_match.fit import RateFor, document_fit_gate
from api.expenses.receipt_hunt.document_claims import load_document_claims, shared_document_warning
from api.invoices.service import OperationOutcome
from api.transactions.inbox_underlag import complete_inbox_items_for_booked_transaction, locked_journal_entry_ids, resolve_voucher_linked_entry_ids

__all__ = ["attach_document_to_transaction", "detach_document_from_transaction", "other_verifikat_details"]


def _tx_not_found() -> OperationOutcome:
  return OperationOutcome(ok=False, code="TX_CATEGORIZE_TX_NOT_FOUND")


def _failed(error: BaseException) -> OperationOutcome:
  return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=error)


def _is_immutability_error(error: DBAPIError) -> bool:
  return "BFL_DOCUMENT_IMMUTABILITY" in str(error.orig)


def _s(value: Any) -> str | None:
  return None if value is None else str(value)


class _ReadError(Exception):
  """A read that failed."""


async def _one(ctx: OperationContext, sql: str, params: dict[str, Any]) -> tuple[dict[str, Any] | None, DBAPIError | None]:
  """`.maybeSingle()`: the row (as PostgREST's JSON) or None, and the error a failed read (a malformed id is a cast
  error) answered."""
  try:
    async with ctx.session.begin_nested():
      row = (await ctx.session.execute(text(sql), params)).mappings().one_or_none()
  except DBAPIError as e:
    return None, e
  return (pg_row(row) if row else None), None


async def _many(ctx: OperationContext, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  """Rows of a read whose failure is never "nothing found": raises with the database's message alone."""
  try:
    async with ctx.session.begin_nested():
      return [pg_row(row) for row in (await ctx.session.execute(text(sql), params)).mappings()]
  except DBAPIError as e:
    raise _ReadError(pg_error_message(e)) from e


async def _write(ctx: OperationContext, sql: str, params: dict[str, Any]) -> DBAPIError | None:
  """One write in a savepoint; the database's error when it refused it."""
  try:
    async with ctx.session.begin_nested():
      await ctx.session.execute(text(sql), params)
  except DBAPIError as e:
    return e
  return None


async def _previous_document_stays(ctx: OperationContext, transaction_id: str, document_id: str) -> bool:
  """Whether a pinned document stays underlag when another one takes the pin: the inbox item it came from is matched to
  this transaction, so the booking links it as well. Only a document with no such item leaves with the pin."""
  return bool(
    await _many(
      ctx,
      """SELECT id FROM invoice_inbox_items
          WHERE company_id = :c AND document_id = :d AND matched_transaction_id = :t AND created_supplier_invoice_id IS NULL
          LIMIT 1""",
      {"c": ctx.company_id, "d": document_id, "t": transaction_id},
    )
  )


def other_verifikat_details(document_id: str, held_by_journal_entry_id: str, transaction_journal_entry_id: str | None) -> dict[str, Any]:
  """What the DOC_ATTACH_OTHER_VERIFIKAT refusal carries (crm#1813): the verifikat that holds the document, the one the
  row is booked on, and, when the row is booked, the one call that puts the same underlag on it: a link with copy: true,
  which archives a byte-identical copy there and leaves the original where it is. An unbooked row has no verifikat to
  link yet, so it gets no call, only the ids."""
  details: dict[str, Any] = {
    "journal_entry_id": held_by_journal_entry_id,
    "document_id": document_id,
    "transaction_journal_entry_id": transaction_journal_entry_id,
  }
  if transaction_journal_entry_id:
    details["next"] = {
      "description": "If this row needs the same underlag too (one statement or invoice covering several payments), link a copy to the row's verifikat: "
      + "approval archives a byte-identical copy there and the original stays where it is. "
      + "Do not re-upload or alter the file. On the v1 API: POST /documents/{document_id}/link with the same journal_entry_id and copy: true.",
      "tool": "gnubok_link_document_to_voucher",
      "args": {"document_id": document_id, "journal_entry_id": transaction_journal_entry_id, "copy": True},
    }
  return details


class _OtherHolder(NamedTuple):
  """A bank row other than the target that holds the document."""

  transaction_id: str
  pinned: bool
  """The row's own pin (transactions.document_id); otherwise only an inbox item matched to it."""
  journal_entry_id: str | None
  """The live verifikat that books the row, however it is anchored; None while unbooked."""


async def _other_rows_holding(ctx: OperationContext, transaction_id: str, document_id: str) -> list[_OtherHolder]:
  """The other bank rows that hold a document no verifikat holds yet: the rows it is pinned on, and the rows its unbooked
  inbox item is matched to. Either link carries the document onto the row's verifikat when the row is booked, so both
  count. Whether a row is booked is public.bank_row_anchors' answer. A failed read raises, never "nobody": a row is
  released on what was read."""
  params = {"c": ctx.company_id, "d": document_id, "t": transaction_id}
  pins = await _many(ctx, "SELECT id FROM transactions WHERE company_id = :c AND document_id = :d AND id <> :t", params)
  items = await _many(
    ctx,
    """SELECT matched_transaction_id FROM invoice_inbox_items
        WHERE company_id = :c AND document_id = :d AND matched_transaction_id IS NOT NULL AND matched_transaction_id <> :t
          AND created_journal_entry_id IS NULL AND created_supplier_invoice_id IS NULL""",
    params,
  )
  pinned = {row["id"] for row in pins}
  ids = list(dict.fromkeys([*(row["id"] for row in pins), *(item["matched_transaction_id"] for item in items)]))
  if not ids:
    return []
  anchors = await _many(
    ctx,
    "SELECT transaction_id, journal_entry_id FROM bank_row_anchors WHERE company_id = :c AND transaction_id = ANY(CAST(:ids AS uuid[]))",
    {"c": ctx.company_id, "ids": ids},
  )
  booked_on = {a["transaction_id"]: a["journal_entry_id"] for a in anchors}
  return [_OtherHolder(tx_id, tx_id in pinned, booked_on.get(tx_id)) for tx_id in ids]


async def _release_from_other_rows(ctx: OperationContext, document_id: str, holders: Sequence[_OtherHolder]) -> OperationOutcome | None:
  """Take the document off the unbooked rows that hold it, before it is pinned elsewhere: their pins are cleared and the
  inbox item matched to them is released. Nothing here is best-effort: a link left behind is what lets the old row's
  booking anchor the document on the wrong verifikat (crm#1950). The pins go first: the transactions trigger refuses when
  a booking made the document a verifikat's underlag since the read, and then nothing has changed and the caller asks
  again, which answers with that verifikat. The refusal, or None when the rows have let go."""
  pinned_on = [holder.transaction_id for holder in holders if holder.pinned]
  if pinned_on:
    unpin_error = await _write(
      ctx,
      "UPDATE transactions SET document_id = NULL WHERE company_id = :c AND document_id = :d AND id = ANY(CAST(:ids AS uuid[]))",
      {"c": ctx.company_id, "d": document_id, "ids": pinned_on},
    )
    if unpin_error:
      if _is_immutability_error(unpin_error):
        return OperationOutcome(ok=False, code="DOC_DETACH_CONCURRENT")
      ctx.log.error("attach document: clearing the pin on the row the document leaves failed", cause=error_cause_tag(unpin_error))
      return _failed(unpin_error)

  release_error = await _write(
    ctx,
    """UPDATE invoice_inbox_items SET matched_transaction_id = NULL
        WHERE company_id = :c AND document_id = :d AND matched_transaction_id = ANY(CAST(:ids AS uuid[]))
          AND created_journal_entry_id IS NULL AND created_supplier_invoice_id IS NULL""",
    {"c": ctx.company_id, "d": document_id, "ids": [holder.transaction_id for holder in holders]},
  )
  if release_error:
    ctx.log.error("attach document: releasing the inbox item from the row the document leaves failed", cause=error_cause_tag(release_error))
    return OperationOutcome(ok=False, code="DOC_DETACH_INBOX_UNLINK_FAILED")
  return None


async def attach_document_to_transaction(
  ctx: OperationContext,
  transaction_id: str,
  document_id: str,
  *,
  dry_run: bool = False,
  check_fit: bool = False,
  mismatch_reason: str | None = None,
  rate_for: RateFor | None = None,
) -> OperationOutcome:
  """Pin document_id to the transaction. Idempotent: attaching the document already pinned is a no-op success; attaching
  another replaces the pin (logged as a rättelse) unless the current one is räkenskapsinformation. A document another
  unbooked row holds moves here. `check_fit` refuses a document that plainly belongs to another purchase
  (DOC_ROW_MISMATCH); `mismatch_reason`, why it belongs here anyway, lets it through. Success data `{transaction_id,
  document_id, previous_document_id, journal_entry_id, moved_from_transaction_ids}`."""
  session, company_id = ctx.session, ctx.company_id
  # A failed read answers 404 like a missing row (a malformed id is a cast error in Postgres).
  tx, tx_error = await _one(
    ctx,
    """SELECT id, document_id, journal_entry_id, description, original_description, merchant_name, amount, currency, amount_sek,
              exchange_rate, instructed_amount, instructed_currency, date
         FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c""",
    {"id": transaction_id, "c": company_id},
  )
  if tx_error or not tx:
    return _tx_not_found()
  tx_journal_entry_id: str | None = tx["journal_entry_id"]

  async def row_entry_id() -> str | None:
    """The verifikat the row is booked on, directly or through a voucher link."""
    return tx_journal_entry_id or (await resolve_voucher_linked_entry_ids(session, company_id, [transaction_id])).get(transaction_id)

  previous_document_id: str | None = tx["document_id"]
  previous_file_name: str | None = None
  # The verifikat the row is booked on, when its pinned document is already that verifikat's underlag: the new document
  # joins it beside the pin.
  beside_pin_on: str | None = None

  # The pinned document is räkenskapsinformation and is never replaced (the transactions trigger refuses moving it). On
  # the row's own verifikat the new document is one more underlag: the posted entry does not change and nothing is
  # removed, so no storno is needed (BFL 5 kap 6-7 §§). Only a pin held by another verifikat keeps the refusal.
  if previous_document_id and previous_document_id != document_id:
    existing, existing_error = await _one(
      ctx, "SELECT journal_entry_id, file_name FROM document_attachments WHERE id = :id AND company_id = :c", {"id": previous_document_id, "c": company_id}
    )
    if existing_error:
      return _failed(existing_error)
    pin_entry_id = existing["journal_entry_id"] if existing else None
    if pin_entry_id:
      if pin_entry_id != await row_entry_id():
        return OperationOutcome(ok=False, code="DOC_ATTACH_REPLACES_POSTED", details={"previous_document_id": previous_document_id})
      beside_pin_on = pin_entry_id
    previous_file_name = existing["file_name"] if existing else None

  document, doc_error = await _one(
    ctx,
    "SELECT id, file_name, mime_type, journal_entry_id FROM document_attachments WHERE id = CAST(:id AS uuid) AND company_id = :c",
    {"id": document_id, "c": company_id},
  )
  if doc_error or not document:
    return OperationOutcome(ok=False, code="DOC_NOT_FOUND")

  # A document that already serves as underlag for a DIFFERENT verifikat cannot be pinned here. The same verifikat (a
  # bulk-booked transaction is anchored through transaction_voucher_links) is an idempotent re-attach.
  doc_journal_entry_id: str | None = document["journal_entry_id"]
  if doc_journal_entry_id and doc_journal_entry_id != tx_journal_entry_id:
    voucher_linked = (await resolve_voucher_linked_entry_ids(session, company_id, [transaction_id])).get(transaction_id)
    if doc_journal_entry_id != voucher_linked:
      return OperationOutcome(
        ok=False,
        code="DOC_ATTACH_OTHER_VERIFIKAT",
        details=other_verifikat_details(document_id, doc_journal_entry_id, tx_journal_entry_id or voucher_linked),
      )

  # The two sides are compared before anything is written (crm#1479): once the row is booked the document is underlag for
  # good. Re-attaching the document already pinned changes nothing and is not judged again.
  if check_fit and previous_document_id != document_id:
    mismatch = await document_fit_gate(session, company_id, mismatch_reason, rate_for=rate_for)(document_id, tx)
    if mismatch:
      return OperationOutcome(ok=False, code=mismatch["code"], details=mismatch["details"], message_sv=mismatch["messageSv"])

  # The document sits on one bank row at a time (crm#1950): the rows that hold it now let go when it is pinned here. A
  # document already on this row's verifikat moves nowhere (the transactions trigger keeps every pin on it). A row a
  # verifikat books is never emptied this way: its document is that verifikat's underlag even when the link itself never
  # landed (a locked period), so the answer is the one for a document on another verifikat, with the row named.
  try:
    holders = [] if doc_journal_entry_id else await _other_rows_holding(ctx, transaction_id, document_id)
  except _ReadError as e:
    return _failed(e)
  for holder in holders:
    if holder.journal_entry_id:
      return OperationOutcome(
        ok=False,
        code="DOC_ATTACH_OTHER_VERIFIKAT",
        details={
          **other_verifikat_details(document_id, holder.journal_entry_id, await row_entry_id()),
          "held_by_transaction_id": holder.transaction_id,
        },
      )
  moved_from = [holder.transaction_id for holder in holders]
  # The verifikat the document joins on a booked row: the pin's, beside it, or the row's own booking. None while unbooked.
  joins_entry_id = beside_pin_on or tx_journal_entry_id

  if dry_run:
    # A verifikat in a closed or locked period takes no new underlag, so the write can only refuse: the dry run asks the
    # period first and refuses the same way.
    if joins_entry_id and doc_journal_entry_id != joins_entry_id and joins_entry_id in await locked_journal_entry_ids(session, company_id, [joins_entry_id]):
      return _locked_year_refusal(joins_entry_id)
    # What the document says (the hints the pairing was chosen on), and who else already holds it.
    replaces_pin = previous_document_id is not None and previous_document_id != document_id and beside_pin_on is None
    inbox, _ = await _one(
      ctx, "SELECT extracted_data FROM invoice_inbox_items WHERE document_id = :d AND company_id = :c LIMIT 1", {"d": document_id, "c": company_id}
    )
    try:
      claims = await load_document_claims(session, company_id, [document_id])
      previous_stays = replaces_pin and previous_document_id is not None and await _previous_document_stays(ctx, transaction_id, previous_document_id)
    except Exception as e:
      return _failed(e)
    extracted = _object(inbox["extracted_data"] if inbox else None)
    preview: dict[str, Any] = {
      "transaction_id": transaction_id,
      "transaction_description": tx["merchant_name"] or tx["description"] or None,
      "transaction_amount": tx["amount"],
      "transaction_currency": tx["currency"],
      "transaction_date": tx["date"],
      "document_id": document_id,
      "document_file_name": document["file_name"],
      "document_mime_type": document["mime_type"],
      "document_vendor_name": _object(extracted.get("supplier")).get("name") or None,
      "document_amount": _object(extracted.get("totals")).get("total") or None,
      "document_currency": _object(extracted.get("invoice")).get("currency") or None,
      "document_invoice_date": _object(extracted.get("invoice")).get("invoiceDate") or None,
      "previous_document_id": previous_document_id,
      "previous_document_file_name": previous_file_name,
      "replaces_document": replaces_pin,
      # The replaced pin still reaches the booking through its inbox item, matched to this transaction: both documents
      # become underlag, the new one is added.
      "previous_document_stays": previous_stays,
      # The row is booked and its pin is the verifikat's underlag: this document is added to that verifikat beside it.
      "adds_to_verifikat": beside_pin_on is not None,
      "transaction_booked": tx_journal_entry_id is not None,
      "journal_entry_id": tx_journal_entry_id,
      # The unbooked rows the document leaves when this is approved.
      "moves_from_transaction_ids": moved_from,
      # Those rows, and the proposals still waiting for the same document.
      "shared_document_warning": shared_document_warning(
        [
          *(claim for claim in claims.get(document_id, []) if claim["operation_id"] is not None),
          *({"document_id": document_id, "operation_id": None, "transaction_id": tx_id, "journal_entry_id": None} for tx_id in moved_from),
        ],
        {"transaction_id": transaction_id},
      ),
    }
    # The caller's reason for a document that may look like another purchase's.
    if check_fit and mismatch_reason:
      preview["mismatch_reason"] = mismatch_reason
    return OperationOutcome(ok=True, dry_run=True, preview=preview)

  # The rows the document leaves let go before it is pinned or linked here: once it is a verifikat's underlag no pin on
  # it can be cleared.
  if holders:
    # The period is asked before the document leaves its row: moved first, it would sit on a row whose verifikat can
    # never reference it.
    if joins_entry_id and joins_entry_id in await locked_journal_entry_ids(session, company_id, [joins_entry_id]):
      return _locked_year_refusal(joins_entry_id)
    refusal = await _release_from_other_rows(ctx, document_id, holders)
    if refusal:
      return refusal
    ctx.log.info(
      "attach document: the document left the rows that held it", document_id=document_id, transaction_id=transaction_id, moved_from_transaction_ids=moved_from
    )

  if beside_pin_on:
    return await _attach_beside_pin(ctx, transaction_id, document_id, doc_journal_entry_id, beside_pin_on, moved_from)

  # UPDATE ... RETURNING: the journal_entry_id we propagate against reflects any categorize that committed first.
  post_update, update_error = await _one(
    ctx,
    "UPDATE transactions SET document_id = :d WHERE id = :id AND company_id = :c RETURNING journal_entry_id",
    {"d": document_id, "id": transaction_id, "c": company_id},
  )
  if update_error:
    if _is_immutability_error(update_error):
      return OperationOutcome(ok=False, code="DOC_ATTACH_REPLACES_POSTED", details={"previous_document_id": previous_document_id})
    ctx.log.error("attach document: transaction update failed", cause=error_cause_tag(update_error))
    return _failed(update_error)
  if post_update is None:
    return _tx_not_found()

  await _match_inbox_item(ctx, transaction_id, document_id)

  # Booked transaction: the verifikat references its underlag at once. The period-lock trigger raises on any
  # journal_entry_id write, even a same-value rewrite, so an idempotent re-attach skips it.
  journal_entry_id: str | None = post_update["journal_entry_id"]
  if journal_entry_id and doc_journal_entry_id != journal_entry_id:
    # The caller pinned this document to the bank row its verifikat books.
    link_error = await _link_to_booked_entry(ctx, document_id, journal_entry_id, {"rule_id": "bank_row_document_pin"})
    if link_error:
      if is_period_lock_refusal(pg_error_message(link_error)):
        # The pin (and the inbox back-link) persisted; only the verifikat link was blocked.
        return OperationOutcome(ok=False, code="DOC_ATTACH_PERIOD_LOCKED", details={"journal_entry_id": journal_entry_id})
      ctx.log.error("attach document: propagation to the verifikat failed", cause=error_cause_tag(link_error))
      return OperationOutcome(ok=False, code="DOC_ATTACH_PROPAGATION_FAILED", details={"journal_entry_id": journal_entry_id})

  # Complete matched inbox items against the anchoring verifikat (direct or through a samlingsverifikat's voucher link).
  effective_journal_entry_id = await complete_inbox_items_for_booked_transaction(session, company_id, transaction_id, direct_journal_entry_id=journal_entry_id)

  # Rättelse trail (BFL 5 kap 5 §): a replaced document stays traceable.
  if previous_document_id and previous_document_id != document_id:
    try:
      await append_processing_history_with_session(
        session,
        AppendEventInput(
          company_id=company_id,
          correlation_id=transaction_id,
          aggregate_type="BankTransaction",
          aggregate_id=transaction_id,
          event_type="TransactionDocumentReplaced",
          payload={
            "transaction_id": transaction_id,
            "previous_document_id": previous_document_id,
            "new_document_id": document_id,
            "journal_entry_id": effective_journal_entry_id,
          },
          actor={"type": "user", "id": str(ctx.user_id)},
          occurred_at=datetime.now(UTC),
        ),
      )
    except Exception as log_err:
      ctx.log.error("attach document: rättelse event failed", error=str(log_err))  # noqa: TRY400 - logged as the TS log.error did

  return OperationOutcome(
    ok=True,
    data={
      "transaction_id": transaction_id,
      "document_id": document_id,
      "previous_document_id": previous_document_id,
      "journal_entry_id": effective_journal_entry_id,
      "moved_from_transaction_ids": moved_from,
    },
  )


def _object(value: Any) -> Mapping[str, Any]:
  """A JSON object read by key; anything else has no keys."""
  return value if isinstance(value, Mapping) else {}


async def _match_inbox_item(ctx: OperationContext, transaction_id: str, document_id: str) -> None:
  """The inbox item the document came from reads "Kopplad" from now on. Best-effort: the (compliant) attach must not roll
  back over it."""
  error = await _write(
    ctx,
    """UPDATE invoice_inbox_items SET matched_transaction_id = :t
        WHERE document_id = :d AND company_id = :c AND matched_transaction_id IS NULL AND created_supplier_invoice_id IS NULL""",
    {"t": transaction_id, "d": document_id, "c": ctx.company_id},
  )
  if error:
    ctx.log.error("attach document: inbox back-link failed", cause=error_cause_tag(error))


async def _link_to_booked_entry(ctx: OperationContext, document_id: str, journal_entry_id: str, evidence: Mapping[str, Any]) -> DBAPIError | None:
  """Point the document at the verifikat that books its bank row. The request scope (link_basis_columns) says who
  confirmed it; the audit trigger on document_attachments keeps when. The write error, or None."""
  basis = link_basis_columns("user_confirmed", evidence)
  return await _write(
    ctx,
    """UPDATE document_attachments SET journal_entry_id = :je, link_basis = :basis, link_evidence = CAST(:evidence AS jsonb)
        WHERE id = :id AND company_id = :c""",
    {
      "je": journal_entry_id,
      "basis": basis["link_basis"],
      "evidence": None if basis["link_evidence"] is None else json.dumps(basis["link_evidence"]),
      "id": document_id,
      "c": ctx.company_id,
    },
  )


def _locked_year_refusal(journal_entry_id: str) -> OperationOutcome:
  """A verifikat in a locked or closed year takes no document; nothing was written. The code is the PERIOD_LOCKED this
  operation publishes; the sentences are the ones every document door gives (DOC_UPLOAD_PERIOD_LOCKED), and the next step
  is this operation's own for a locked year (DOC_ATTACH_PERIOD_LOCKED): the document is already stored, so no new
  upload."""
  answer = get_error_entry("DOC_UPLOAD_PERIOD_LOCKED")
  own = get_error_entry("DOC_ATTACH_PERIOD_LOCKED")
  assert answer is not None and own is not None
  return OperationOutcome(
    ok=False,
    code="PERIOD_LOCKED",
    details={"journal_entry_id": journal_entry_id},
    message_sv=answer.message_sv,
    message_en=answer.message_en,
    remediation=own.remediation,
  )


async def _attach_beside_pin(
  ctx: OperationContext, transaction_id: str, document_id: str, doc_journal_entry_id: str | None, journal_entry_id: str, moved_from: list[str]
) -> OperationOutcome:
  """Add a document to the verifikat of a booked row whose pinned document is already that verifikat's underlag: a second
  receipt, the invoice beside a payment confirmation. The pin stays and the posted entry is untouched; the verifikat gains
  one more underlag (BFL 5 kap 6-7 §§). The link is written first, so a closed or locked period refuses with nothing
  written. The inbox item the document came from then reads matched and handled, as after a pin."""
  if doc_journal_entry_id != journal_entry_id:
    link_error = await _link_to_booked_entry(ctx, document_id, journal_entry_id, {"rule_id": "bank_row_extra_underlag"})
    if link_error:
      if is_period_lock_refusal(pg_error_message(link_error)):
        return _locked_year_refusal(journal_entry_id)
      ctx.log.error("attach document: adding underlag to the verifikat failed", cause=error_cause_tag(link_error))
      return _failed(link_error)

  await _match_inbox_item(ctx, transaction_id, document_id)
  await complete_inbox_items_for_booked_transaction(ctx.session, ctx.company_id, transaction_id, direct_journal_entry_id=journal_entry_id)
  return OperationOutcome(
    ok=True,
    data={
      "transaction_id": transaction_id,
      "document_id": document_id,
      # Nothing was replaced: the pin stays beside the added document.
      "previous_document_id": None,
      "journal_entry_id": journal_entry_id,
      "moved_from_transaction_ids": moved_from,
    },
  )


async def detach_document_from_transaction(ctx: OperationContext, transaction_id: str, *, dry_run: bool = False) -> OperationOutcome:
  """Take the document off a transaction that is not booked against it. A transaction with no document answers
  success. Success data `{transaction_id, document_id: None, detached_document_id}`."""
  session, company_id = ctx.session, ctx.company_id
  tx, fetch_error = await _one(
    ctx, "SELECT id, document_id FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c", {"id": transaction_id, "c": company_id}
  )
  if fetch_error or not tx:
    return _tx_not_found()

  pinned_document_id = _s(tx["document_id"])
  if pinned_document_id:
    doc, doc_error = await _one(
      ctx, "SELECT journal_entry_id FROM document_attachments WHERE id = :id AND company_id = :c", {"id": pinned_document_id, "c": company_id}
    )
    if doc_error:
      return _failed(doc_error)
    if doc and doc["journal_entry_id"]:
      return OperationOutcome(ok=False, code="DOC_DETACH_POSTED", details={"document_id": pinned_document_id})

  if dry_run:
    try:
      async with session.begin_nested():
        items = (
          await session.execute(
            text("SELECT id FROM invoice_inbox_items WHERE company_id = :c AND matched_transaction_id = :t AND created_journal_entry_id IS NULL"),
            {"c": company_id, "t": transaction_id},
          )
        ).all()
    except DBAPIError as e:
      return _failed(e)
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "transaction_id": transaction_id,
        "document_id": pinned_document_id,
        "would_detach": pinned_document_id is not None,
        "released_inbox_item_ids": [str(i.id) for i in items],
      },
    )

  # Step 1: release the inbox back-link before the pin, else the next booking anchors the detached document.
  try:
    async with session.begin_nested():
      await session.execute(
        text(
          """UPDATE invoice_inbox_items SET matched_transaction_id = NULL
              WHERE company_id = :c AND matched_transaction_id = :t AND created_journal_entry_id IS NULL"""
        ),
        {"c": company_id, "t": transaction_id},
      )
  except DBAPIError as e:
    # Coded cause only: raw driver messages can quote row values.
    ctx.log.error("detach document: inbox unlink failed", cause=error_cause_tag(e))  # noqa: TRY400 - logged as the TS log.error did
    return OperationOutcome(ok=False, code="DOC_DETACH_INBOX_UNLINK_FAILED")

  # Step 2: clear the pin only if it is still the document read above (or still empty).
  pin_predicate = "document_id = :d" if pinned_document_id else "document_id IS NULL"
  try:
    async with session.begin_nested():
      cleared = (
        await session.execute(
          text(f"UPDATE transactions SET document_id = NULL WHERE id = :id AND company_id = :c AND {pin_predicate} RETURNING id"),
          {"id": transaction_id, "c": company_id, "d": pinned_document_id},
        )
      ).first()
  except DBAPIError as e:
    if _is_immutability_error(e):
      return OperationOutcome(ok=False, code="DOC_DETACH_POSTED", details={"document_id": pinned_document_id})
    ctx.log.error("detach document: transaction update failed", cause=error_cause_tag(e))  # noqa: TRY400 - logged as the TS log.error did
    return _failed(e)
  if cleared is None:
    return OperationOutcome(ok=False, code="DOC_DETACH_CONCURRENT")

  return OperationOutcome(ok=True, data={"transaction_id": transaction_id, "document_id": None, "detached_document_id": pinned_document_id})
