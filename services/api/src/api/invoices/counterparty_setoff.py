"""Kvittning: set off a customer invoice against a supplier invoice of the same counterparty, the one service every door calls (port of
src/lib/invoices/counterparty-setoff/book.ts, ids.ts and business-event.ts): the dashboard routes, the v1 operation and the staged
MCP tool.

The booking itself is one savepoint, api.parties.setoff_rpc.book_counterparty_setoff, reached through its engine door
(commit_counterparty_setoff) by the posting port's commit_sql_posting: the verifikat (Dr 244x / Cr 151x, and 3740 for an
öresavrundning the set-off absorbs), both invoices' remaining amounts, a payment row on each side and the set-off row. This module
plans and previews, refuses what it can before the database is asked, records the posting port's event, and after the booking does the
best-effort rest: the kvittningsavräkning archived as underlag, the paid events, the stale match suggestions and a befarad kundförlust
reserve the payment made unnecessary.
"""

from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha1
from typing import Any
from uuid import UUID

from sqlalchemy.exc import DBAPIError

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.bookkeeping import document_service, posting_port
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.ore_rounding import ore_rounding_line
from api.bookkeeping.rows import pg_error_code, pg_value
from api.bookkeeping.service import BookkeepingDatabaseError
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import today_iso_stockholm
from api.common.port_stub import PortStub
from api.common.zod import js_trim
from api.invoices import counterparty_setoff_note
from api.invoices.clear_settled import clear_settled_invoice_suggestions
from api.invoices.collections_rows import failure_text, read_row
from api.invoices.counterparty_setoff_open_items import load_counterparty_balance as load_counterparty_balance
from api.invoices.counterparty_setoff_plan import SetoffPlan, SetoffRefusal, plan_setoff
from api.invoices.counterparty_setoff_state import SetoffPairState, count_pair_setoffs, load_setoff_pair
from api.invoices.counterparty_setoff_state import resolve_canonical_parties as resolve_canonical_parties
from api.invoices.customer_loss_doubtful import release_doubtful_reserve_after_change
from api.invoices.paid_events import emit_invoice_paid_if_settled, emit_supplier_invoice_paid_if_settled
from api.public_v1 import service as public_v1

_UNIQUE_VIOLATION = "23505"


@dataclass(frozen=True, slots=True)
class BookSetoffInput:
  """book.ts BookSetoffInput."""

  invoice_id: str
  supplier_invoice_id: str
  amount: Decimal | None = None
  """In SEK; the smaller of the two remaining amounts when omitted."""
  setoff_date: str | None = None
  """The verifikat date; today (Stockholm) when omitted."""
  note: str | None = None
  """The agreement or notice the set-off rests on, in a few words."""
  expected_party_id: str | None = None
  """The counterparty the approver saw (a staged operation pins it): refused when the invoices no longer belong to it."""


def setoff_id(invoice_id: str, supplier_invoice_id: str, ordinal: int) -> str:
  """setoffId: the id of the next set-off between the two invoices, a name based UUID (RFC 9562 version 5 layout) over the pair and how
  many set-offs the pair already has, reversed ones included.

  The id is also the voucher's source_id, and journal_entries_counterparty_setoff_live_unique allows one live voucher per source_id.
  Two concurrent clicks on the same pair therefore compute the same id, and the second fails at the draft insert before a voucher
  number is taken, instead of setting off twice."""
  digest = sha1(f"accounted:counterparty-setoff:{invoice_id}:{supplier_invoice_id}:{ordinal}".encode(), usedforsecurity=False).digest()
  return str(UUID(bytes=digest[:16], version=5))


def counterparty_setoff_business_event(plan: SetoffPlan, link_basis: str | None) -> dict[str, Any]:
  """counterpartySetoffBusinessEvent (counterparty.set_off), dated its verifikat: the customer invoice is the subject (the supplier
  invoice is the other side of the same act, named on the set-off row), the counterparty the party, the amount what the two debts
  settle. No VAT: a set-off moves none. SEK only (the planner refuses another currency). Built only while POSTING_EVENTS is on."""
  return {
    "kind": "counterparty.set_off",
    "category": None,
    "occurredOn": plan.setoff_date,
    "subject": {"type": "invoice", "id": plan.invoice.id},
    "party": {"type": "party", "id": plan.party_id},
    "currency": "SEK",
    "amount": plan.amount,
    "amountSek": plan.amount,
    "taxAmounts": [],
    "evidence": {"link_basis": link_basis},
    "mappingVersion": posting_port.mapping_version("counterpartySetoff"),
    "jurisdiction": "SE",
  }


def setoff_preview(plan: SetoffPlan, *, customer_name: str | None, supplier_name: str | None, note: str | None) -> dict[str, Any]:
  """setoffPreview, what a dry run answers: what the set-off would book, in the v1 contract's words. The accounts are the standard ones;
  the booking uses those the invoices' own vouchers booked, which are these unless the company booked others."""
  invoice, supplier_invoice = plan.invoice, plan.supplier_invoice
  lines: list[dict[str, Any]] = [
    {"account_number": resolve_account_role(PINNED_JURISDICTION, "accounts_payable"), "debit_amount": plan.amount, "credit_amount": 0},
    {
      "account_number": resolve_account_role(PINNED_JURISDICTION, "accounts_receivable"),
      "debit_amount": 0,
      "credit_amount": invoice.receivable_cleared,
    },
  ]
  if invoice.ore_rounding != 0:
    line = ore_rounding_line(invoice.ore_rounding, "customer")
    lines.append({"account_number": line["account_number"], "debit_amount": line["debit_amount"], "credit_amount": line["credit_amount"]})
  return pg_value(
    {
      "party_id": plan.party_id,
      "customer_name": customer_name,
      "supplier_name": supplier_name,
      "amount": plan.amount,
      "setoff_date": plan.setoff_date,
      "note": note,
      "invoice": {
        "invoice_id": invoice.id,
        "number": invoice.number,
        "remaining_before": invoice.remaining_before,
        "remaining_after": invoice.remaining_after,
        "status_after": invoice.status_after,
        "ore_rounding": invoice.ore_rounding,
      },
      "supplier_invoice": {
        "supplier_invoice_id": supplier_invoice.id,
        "number": supplier_invoice.number,
        "arrival_number": supplier_invoice.arrival_number,
        "remaining_before": supplier_invoice.remaining_before,
        "remaining_after": supplier_invoice.remaining_after,
        "status_after": supplier_invoice.status_after,
      },
      "net": _net(plan),
      "lines": lines,
    }
  )


def _net(plan: SetoffPlan) -> dict[str, Any]:
  return {"direction": plan.net.direction, "amount": plan.net.amount}


def _refused(code: str, details: dict[str, Any] | None = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, details=pg_value(details))


def _is_unique_violation(error: Exception) -> bool:
  if isinstance(error, BookkeepingDatabaseError):
    return error.pgCode == _UNIQUE_VIOLATION
  return isinstance(error, DBAPIError) and pg_error_code(error) == _UNIQUE_VIOLATION


async def book_counterparty_setoff(ctx: OperationContext, setoff: BookSetoffInput, *, dry_run: bool) -> OperationOutcome:
  """bookCounterpartySetoff: plan, and for a real run book, a set-off. A dry run reads only and answers the preview; a real run answers
  the SetoffBooked JSON once the verifikat is posted, with any `warnings`. The caller checks COUNTERPARTY_SETOFF_ENABLED."""
  session, company_id = ctx.session, ctx.company_id
  state = await load_setoff_pair(session, company_id, setoff.invoice_id, setoff.supplier_invoice_id)
  if isinstance(state, str):
    return _refused(state)

  today = today_iso_stockholm()
  setoff_date = setoff.setoff_date if setoff.setoff_date is not None else today
  plan = plan_setoff(invoice=state.invoice, supplier_invoice=state.supplier_invoice, amount=setoff.amount, setoff_date=setoff_date, today=today)
  if isinstance(plan, SetoffRefusal):
    return _refused(plan.code, plan.details)
  if setoff.expected_party_id and setoff.expected_party_id != plan.party_id:
    return _refused("SETOFF_PARTY_MISMATCH", {"expected_party_id": setoff.expected_party_id})

  lock = await public_v1.check_period_lock(session, company_id, setoff_date)
  if lock["locked"]:
    return _refused("SETOFF_PERIOD_LOCKED", {"setoff_date": setoff_date, "reason": lock["reason"]})
  if lock.get("reason") == "no_fiscal_period":
    return _refused("SETOFF_NO_FISCAL_PERIOD", {"setoff_date": setoff_date})

  note = js_trim(setoff.note or "") or None
  if dry_run:
    preview = setoff_preview(plan, customer_name=state.customer_name, supplier_name=state.supplier_name, note=note)
    return OperationOutcome(ok=True, dry_run=True, preview=preview)

  ordinal = await count_pair_setoffs(session, company_id, plan.invoice.id, plan.supplier_invoice.id)
  booking: dict[str, Any] = {
    "setoff_id": setoff_id(plan.invoice.id, plan.supplier_invoice.id, ordinal),
    "invoice_id": plan.invoice.id,
    "supplier_invoice_id": plan.supplier_invoice.id,
    "amount": plan.amount,
    "setoff_date": plan.setoff_date,
    "note": note,
  }
  # The posting port (its SQL step): the set-off's one event, linked to the verifikat before its number is drawn. Off: nothing is built.
  try:
    business_events = await posting_port.record_events_for_sql(
      session, company_id, events=lambda: [counterparty_setoff_business_event(plan, link_basis_columns("user_created")["link_basis"])]
    )
  except PortStub:
    raise
  except Exception as error:
    # strict: an event that could not be recorded stops the booking before any number.
    ctx.log.exception("counterparty set-off: business event not recorded (strict)", error=failure_text(error))
    return _refused("SETOFF_BOOKING_FAILED")
  if business_events is not None:
    booking["business_events"] = business_events

  try:
    async with session.begin_nested():
      result = await posting_port.commit_sql_posting(session, company_id, ctx.user_id, fn="book_counterparty_setoff", args=[booking])
  except PortStub:
    raise
  except Exception as error:
    # The live-voucher index or the set-off row's key: another booking of the same set-off got there first.
    if _is_unique_violation(error):
      return _refused("SETOFF_RACE")
    ctx.log.exception("book_counterparty_setoff RPC error", error=failure_text(error), invoiceId=plan.invoice.id, supplierInvoiceId=plan.supplier_invoice.id)
    return _refused("SETOFF_BOOKING_FAILED")
  if not result:
    return _refused("SETOFF_BOOKING_FAILED")
  if not result["ok"]:
    return _refused(result["code"], result.get("details"))

  underlag_id = await _archive_setoff_note(ctx, plan, state, result, note)
  warnings = []
  if underlag_id is None:
    warnings.append(
      {
        "code": "SETOFF_UNDERLAG_NOT_ARCHIVED",
        "message_sv": "Kvittningen är bokförd men kvittningsavräkningen kunde inte arkiveras på verifikatet. Bifoga den eller avtalet manuellt.",
        "message_en": "The set-off is booked but the set-off note could not be archived on the voucher. Attach it or the agreement by hand.",
      }
    )
  await _after_setoff_booked(ctx, plan, result)

  invoice, supplier_invoice = result["invoice"], result["supplier_invoice"]
  data = {
    **{key: result[key] for key in ("setoff_id", "journal_entry_id", "voucher_series", "voucher_number", "party_id", "amount")},
    "setoff_date": plan.setoff_date,
    "invoice": {key: invoice[key] for key in ("invoice_id", "status", "remaining_amount")},
    "supplier_invoice": {key: supplier_invoice[key] for key in ("supplier_invoice_id", "status", "remaining_amount")},
    "net": _net(plan),
    "underlag_document_id": underlag_id,
  }
  return OperationOutcome(ok=True, data=pg_value(data), warnings=warnings)


async def _archive_setoff_note(ctx: OperationContext, plan: SetoffPlan, state: SetoffPairState, result: dict[str, Any], note: str | None) -> str | None:
  """Archive the kvittningsavräkning on the committed verifikat. Never raises: a missing note is a warning, the verifikat already
  refers to both invoices."""
  session, company = ctx.session, str(ctx.company_id)
  try:
    async with session.begin_nested():
      settings = await read_row(session, "SELECT company_name, org_number FROM company_settings WHERE company_id = CAST(:c AS uuid)", c=company) or {}
      party = (
        await read_row(
          session,
          "SELECT display_name, legal_name, org_number FROM parties WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)",
          c=company,
          id=plan.party_id,
        )
        or {}
      )
      names = (party.get("legal_name"), party.get("display_name"), state.customer_name, state.supplier_name)
      booked_ore = result.get("ore_rounding")
      pdf = await counterparty_setoff_note.render_setoff_note(
        counterparty_setoff_note.SetoffNoteInput(
          company_name=settings.get("company_name"),
          company_org_number=settings.get("org_number"),
          counterparty_name=next((name for name in names if name is not None), None),
          counterparty_org_number=party.get("org_number"),
          setoff_date=plan.setoff_date,
          voucher_label=format_voucher(result) if result["voucher_series"] and result["voucher_number"] else None,
          amount=plan.amount,
          # What the verifikat booked, as the booking answered it under its row locks.
          ore_rounding=plan.invoice.ore_rounding if booked_ore is None else booked_ore,
          invoice=counterparty_setoff_note.SetoffNoteInvoice(
            number=plan.invoice.number,
            invoice_date=state.invoice.invoice_date,
            total=state.invoice.total,
            remaining_before=plan.invoice.remaining_before,
            remaining_after=plan.invoice.remaining_after,
            applied=plan.invoice.applied,
          ),
          supplier_invoice=counterparty_setoff_note.SetoffNoteSupplierInvoice(
            number=plan.supplier_invoice.number,
            arrival_number=plan.supplier_invoice.arrival_number,
            invoice_date=state.supplier_invoice.invoice_date,
            total=state.supplier_invoice.total,
            remaining_before=plan.supplier_invoice.remaining_before,
            remaining_after=plan.supplier_invoice.remaining_after,
          ),
          net=plan.net,
          receivable_account=result["receivable_account"],
          payable_account=result["payable_account"],
          note=note,
          generated_at=today_iso_stockholm(),
        )
      )
      document = await document_service.upload_document(
        session,
        ctx.user_id,
        ctx.company_id,
        {"name": counterparty_setoff_note.setoff_note_filename(plan.setoff_date, plan.invoice.number), "buffer": pdf, "type": "application/pdf"},
        # The set-off's own note on the set-off's own verifikat.
        {
          "upload_source": "system",
          "journal_entry_id": result["journal_entry_id"],
          "linkBasis": link_basis_columns("system_derived"),
          "extractionOwner": "none",
        },
      )
    return str(document["id"])
  except Exception as error:
    ctx.log.exception("failed to archive the set-off note", error=failure_text(error), journalEntryId=result["journal_entry_id"])
    return None


async def _after_setoff_booked(ctx: OperationContext, plan: SetoffPlan, result: dict[str, Any]) -> None:
  """What follows a payment, for each side the set-off settled. Best-effort: the set-off is booked."""
  session, company = ctx.session, str(ctx.company_id)
  invoice_status, supplier_status = result["invoice"]["status"], result["supplier_invoice"]["status"]
  try:
    async with session.begin_nested():
      invoice, supplier_invoice = [
        pg_value(await read_row(session, f"SELECT * FROM {table} WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)", c=company, id=id_))
        for table, id_ in (("invoices", plan.invoice.id), ("supplier_invoices", plan.supplier_invoice.id))
      ]
      who = {"userId": str(ctx.user_id), "companyId": company}
      if invoice is not None:
        await emit_invoice_paid_if_settled(
          session, {"newStatus": invoice_status, "invoice": invoice, "paymentAmount": plan.amount, "paymentDate": plan.setoff_date, **who}
        )
      if supplier_invoice is not None:
        await emit_supplier_invoice_paid_if_settled(
          session, {"newStatus": supplier_status, "supplierInvoice": supplier_invoice, "paymentAmount": plan.amount, **who}
        )
      if invoice_status == "paid":
        await clear_settled_invoice_suggestions(session, ctx.company_id, "invoice", plan.invoice.id)
      if supplier_status == "paid":
        await clear_settled_invoice_suggestions(session, ctx.company_id, "supplier_invoice", plan.supplier_invoice.id)
  except Exception as error:
    ctx.log.warning("counterparty set-off: follow-up after booking failed", error=failure_text(error), setoffId=result["setoff_id"])
  # A befarad kundförlust reserve the set-off made (partly) unnecessary.
  await release_doubtful_reserve_after_change(
    session, ctx.company_id, ctx.user_id, {"invoiceId": plan.invoice.id, "entryDate": plan.setoff_date, "trigger": "payment"}
  )
