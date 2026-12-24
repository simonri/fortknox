"""Booking an incoming payment against its customer invoice without a person (crm#2226), for a company that switched it on:
company_settings.auto_book_customer_payments, default off (port of src/lib/invoices/customer-payment-auto-book.ts, ported ahead by
banking.delta.18).

The rule is the payer's own word. The bank row's reference field holds an OCR-shaped number (digits only, at least
MIN_REFERENCE_KEY_DIGITS of them, a distinctive key of the invoice) that names exactly one open customer invoice, in the row's
currency. Then the match is booked through book_customer_bank_match, the function a person's confirmation books with, so every
refusal it has holds here too; a match nobody confirmed is also refused when a verifikat it posts would move a ruta of a
momsdeklaration already filed. A refusal leaves the row with its suggestion.

A Bankgirot deposit whose split explains the whole row, with every part naming its own invoice by the same rule, is booked as one
samlingsverifikat through match_transaction_batch, once its dry run has passed the same filed momsdeklaration check.

Both book as the system actor. Inside a request made with a key the key stays the actor, so its unattended ceiling still caps the
booking.
"""

import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.actor_context import CommitActor, get_actor, run_with_actor
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.unattended_ceiling import actor_unattended_ceiling, debit_total, unattended_ceiling_refusal
from api.common.js_error import error_message
from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.common.zod import js_trim
from api.invoices.duplicate_guard_currency import normalize_currency_code
from api.invoices.invoice_matching import CONFIDENCE
from api.invoices.ocr_keys import MIN_REFERENCE_KEY_DIGITS, distinctive_reference_keys, invoices_named_by_reference
from api.money import to_double
from api.transactions.deposit_split_booking import DepositSplitBooking
from api.transactions.external_id import amount_to_ore
from api.vat.voucher_filed_period_warning import filed_period_voucher_warning

log = create_logger("invoices/customer-payment-auto-book")

AUTO_BOOK_MATCH_METHOD = "auto_exact_reference"
"""payment_match_log.match_method of a payment booked by this rule."""
AUTO_BOOK_RULE_ID = "customer_payment_exact_reference"
"""link_evidence.rule_id of a payment booked by this rule."""
AUTO_BOOK_ACTOR_LABEL = "Kundbetalning med OCR"
"""The label the system actor commits under."""

# The credentials whose own ceiling and record a booking keeps.
_KEY_ACTORS = ("api_key", "mcp_oauth", "service_account")
_OCR_SHAPE = re.compile(r"[0-9][0-9 ]*")


async def read_customer_payment_auto_book(session: AsyncSession, company_id: UUID | str) -> bool:
  """The company's switch. No settings row and a failed read are off: an unreadable switch never books."""
  try:
    async with session.begin_nested():
      on = (await session.execute(text("SELECT auto_book_customer_payments FROM company_settings WHERE company_id = :c"), {"c": company_id})).scalar()
  except DBAPIError as err:
    log.warn("auto-book switch unreadable; payments stay suggestions", {"companyId": str(company_id), "error": error_message(err)})
    return False
  return on is True


def ocr_shaped_reference(reference: str | None) -> str | None:
  """The digits of a reference field that reads as an OCR number: digits with at most spaces between them. A field with words in
  it ("Faktura 1234") is a message, not an OCR number, and names nothing here."""
  trimmed = js_trim(reference or "")
  if not _OCR_SHAPE.fullmatch(trimmed):
    return None
  digits = trimmed.replace(" ", "")
  return digits if len(digits) >= MIN_REFERENCE_KEY_DIGITS else None


def invoice_named_exactly(reference: str | None, currency: str | None, invoices: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
  """The one open invoice an OCR-shaped reference names in `currency`, or None: no such reference, no invoice or several named, a
  key not distinctive enough to trust on its own, or another currency."""
  digits = ocr_shaped_reference(reference)
  if not digits:
    return None
  named = invoices_named_by_reference(invoices, digits)
  if len(named) != 1:
    return None
  [invoice] = named
  if digits not in distinctive_reference_keys(invoice.get("invoice_number")):
    return None
  return invoice if normalize_currency_code(invoice.get("currency")) == normalize_currency_code(currency) else None


async def _as_auto_booker[T](fn: Callable[[], Awaitable[T]]) -> T:
  """Run `fn` as the system actor, unless a key is the actor: then its ceiling and record stand."""
  outer = get_actor()
  if outer is not None and outer.type in _KEY_ACTORS:
    return await fn()
  return await run_with_actor(CommitActor("system", AUTO_BOOK_ACTOR_LABEL), fn)


async def auto_book_customer_payment(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, op_log: Any, tx: Mapping[str, Any], invoice: Mapping[str, Any]
) -> dict[str, Any]:
  """Book `tx` against `invoice` as a match nobody confirmed: book_customer_bank_match's own outcome. A refusal books nothing and
  the caller keeps the suggestion."""
  # Imported here: the booking side reaches the settlement modules, which the ingest composition loads through this module.
  from api.invoices.book_customer_bank_match import book_customer_bank_match

  ctx = OperationContext(session=session, company_id=str(company_id), user_id=str(user_id), log=op_log)
  confidence = CONFIDENCE.OCR_REFERENCE_MATCH
  return await _as_auto_booker(
    lambda: book_customer_bank_match(
      ctx,
      {
        "transactionId": tx["id"],
        "invoiceId": invoice["id"],
        "overrideVia": "auto_exact_reference",
        "unattended": {
          "match": {"method": AUTO_BOOK_MATCH_METHOD, "confidence": confidence},
          "linkBasis": {"basis": "rule_ocr_reference", "evidence": {"rule_id": AUTO_BOOK_RULE_ID, "score": confidence}},
        },
      },
    )
  )


def exact_reference_split_allocations(
  parts: Sequence[Mapping[str, Any]], suggestions: Sequence[Mapping[str, Any]], invoices: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]] | None:
  """The allocations [{invoice_id, amount}] of a complete Bankgirot deposit split when every part names its invoice exactly and
  that invoice is the one the split suggested for it, each invoice once, no part above what is left on its invoice; else None."""
  if len(parts) < 2 or len(suggestions) != len(parts):
    return None
  seen: set[str] = set()
  allocations: list[dict[str, Any]] = []
  for part, suggestion in zip(parts, suggestions, strict=True):
    if suggestion.get("suggestion_reason") != "ocr_exact" or not suggestion["suggested_invoice_id"]:
      return None
    amount = abs(part["amount"])
    if not amount > 0:
      return None
    invoice = invoice_named_exactly(part.get("reference"), part.get("currency"), invoices)
    if invoice is None or str(invoice["id"]) != str(suggestion["suggested_invoice_id"]) or str(invoice["id"]) in seen:
      return None
    remaining = invoice.get("remaining_amount") if invoice.get("remaining_amount") is not None else invoice.get("total")
    if amount_to_ore(amount) > amount_to_ore(to_double(remaining if remaining is not None else 0)):
      return None
    seen.add(str(invoice["id"]))
    allocations.append({"invoice_id": invoice["id"], "amount": amount})
  return allocations


async def auto_book_split_deposit(ctx: Mapping[str, Any], transaction_id: str, allocations: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
  """Book a deposit's split as one samlingsverifikat nobody confirmed: the batch match's dry run first, refused when its verifikat
  or a sale it books first would move a ruta of a filed momsdeklaration, then the batch match itself.

  `ctx`: {session, company_id, user_id, log}. {ok: True, journalEntryId} or {ok: False, code, details?}."""
  from api.transactions.match_batch import match_transaction_batch

  session, company_id, user_id, op_log = ctx["session"], ctx["company_id"], ctx["user_id"], ctx["log"]
  body = {"allocations": [{"kind": "customer_invoice", "invoice_id": a["invoice_id"], "amount": a["amount"]} for a in allocations]}

  async def book() -> dict[str, Any]:
    dry = await match_transaction_batch(session, company_id, user_id, op_log, transaction_id, body, dry_run=True)
    if not dry.ok:
      return {"ok": False, "code": dry.code, "details": dry.details}
    if not dry.dry_run:
      return {"ok": False, "code": "AUTO_BOOK_DRY_RUN_MISSING"}
    preview: Mapping[str, Any] = dry.preview
    postings: list[dict[str, Any]] = []
    if preview.get("expected_entry_date") and preview.get("expected_lines"):
      lines = [{"account_number": ln["account_number"], "debit_amount": ln["debit"], "credit_amount": ln["credit"]} for ln in preview["expected_lines"]]
      postings.append({"entry_date": preview["expected_entry_date"], "lines": lines})
    for sale in preview.get("sale_entries") or []:
      entry = sale.get("journal_entry")
      if entry and entry.get("entry_date") and entry.get("lines"):
        postings.append({"entry_date": entry["entry_date"], "lines": entry["lines"]})
    if not postings:
      return {"ok": False, "code": "AUTO_BOOK_DRY_RUN_MISSING"}
    # A key's unattended ceiling, on every verifikat the batch posts, before the first.
    if actor_unattended_ceiling() is not None:
      for posting in postings:
        over_ceiling = unattended_ceiling_refusal(debit_total(posting["lines"]))
        if over_ceiling:
          return {"ok": False, "code": over_ceiling.code, "details": {"attempted": over_ceiling.attempted, "limit": over_ceiling.limit}}
    for posting in postings:
      try:
        async with session.begin_nested():
          filed = await filed_period_voucher_warning(session, company_id, posting, "bank_row")
      except PortStub:
        raise
      except Exception:
        return {"ok": False, "code": "MATCH_INVOICE_UNATTENDED_FILED_VAT_PERIOD", "details": {"entry_date": posting["entry_date"], "check_failed": True}}
      if filed:
        return {"ok": False, "code": "MATCH_INVOICE_UNATTENDED_FILED_VAT_PERIOD", "details": filed["details"]}
    booked = await match_transaction_batch(session, company_id, user_id, op_log, transaction_id, body, via="auto_exact_reference")
    if not booked.ok:
      return {"ok": False, "code": booked.code, "details": booked.details}
    if booked.dry_run:
      return {"ok": False, "code": "AUTO_BOOK_DRY_RUN_MISSING"}
    return {"ok": True, "journalEntryId": booked.data["journal_entry_id"]}

  return await _as_auto_booker(book)


DEPOSIT_SPLIT_BOOKING = DepositSplitBooking(is_on=read_customer_payment_auto_book, allocations=exact_reference_split_allocations, book=auto_book_split_deposit)
"""The invoice blocks' answer to ingest's deposit split question (api.transactions.deposit_split_booking)."""
