"""Prepare bank payments for supplier invoices: one draft payment order per invoice, from one of the company's own accounts (port of
src/lib/payments/orders/prepare.ts).

Eligibility, amount, default date and reference come from the same rules the payment file uses (evaluate_invoice_for_batch), so the two
channels never disagree about what may be paid. The payee adds the invoice's own stated account (resolve_order_payee). Nothing reaches the
bank here: a draft is edited, approved by a person, and only then signed with BankID.

create_payment_orders decides payee_check itself from the supplier card, the invoice and the payments a person already approved; the
warnings below are read back from what it decided.
"""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import uuid4

from sqlalchemy import text

from api.common.composition.payment_attest_gate import PAYMENT_ATTEST_GATE
from api.invoices.service import OperationOutcome
from api.money import sum_ore
from api.onboarding import service as onboarding_service
from api.transactions.operation_context import OperationContext
from api.transactions.payments import create_orders
from api.transactions.payments.bank_days import execution_date_for
from api.transactions.payments.batch_eligibility import evaluate_invoice_for_batch
from api.transactions.payments.order_debtor import load_debtor
from api.transactions.payments.order_events import log_payment_order_events
from api.transactions.payments.order_invoice_document import load_invoice_document_facts, with_invoice_document
from api.transactions.payments.order_payee import resolve_order_payee
from api.transactions.payments.order_status import is_open_payment_order
from api.transactions.payments.order_switched_on import open_payments_door
from api.transactions.payments.payee_alerts import hold_for, load_payee_holds
from api.transactions.payments.supplier_payee import format_payee_label

_RPC_CODES = {
  "sandbox": "PAYMENTS_UNAVAILABLE",
  "ineligible": "PAYMENT_ORDERS_INELIGIBLE",
  "already_in_payment": "PAYMENT_ORDERS_ALREADY_IN_PAYMENT",
  "in_payment_file": "PAYMENT_ORDERS_IN_PAYMENT_FILE",
  "amount_exceeds_remaining": "PAYMENT_ORDERS_AMOUNT_EXCEEDS_REMAINING",
  "currency_mismatch": "PAYMENT_ORDERS_CURRENCY_MISMATCH",
  "payee_mismatch": "PAYMENT_ORDERS_PAYEE_MISMATCH",
  "idempotency_mismatch": "PAYMENT_ORDERS_IDEMPOTENCY_MISMATCH",
  "invalid_payload": "VALIDATION_ERROR",
}

_INVOICES = """
  SELECT id::text AS id, supplier_id::text AS supplier_id, status, approved_at, due_date, remaining_amount, currency, is_credit_note, auto_debit,
         payment_reference, supplier_invoice_number, payee_bankgiro, payee_plusgiro, payee_clearing, payee_account, payee_iban
    FROM supplier_invoices WHERE company_id = :c AND id = ANY(CAST(CAST(:ids AS text[]) AS uuid[]))
"""
_SUPPLIERS = """
  SELECT id::text AS id, name, bankgiro, plusgiro, bank_account, clearing_number, account_number, iban
    FROM suppliers WHERE company_id = :c AND id = ANY(CAST(CAST(:ids AS text[]) AS uuid[]))
"""
_IN_OPEN_FILE = """
  SELECT i.supplier_invoice_id::text AS id FROM supplier_payment_batch_items i JOIN supplier_payment_batches b ON b.id = i.batch_id
   WHERE i.company_id = :c AND b.status = 'created' AND i.supplier_invoice_id = ANY(CAST(CAST(:ids AS text[]) AS uuid[]))
"""
_ORDERS = """
  SELECT id::text AS id, supplier_invoice_id::text AS supplier_invoice_id, status, supplier_invoice_payment_id
    FROM payment_orders WHERE company_id = :c AND supplier_invoice_id = ANY(CAST(CAST(:ids AS text[]) AS uuid[])) ORDER BY created_at, id
"""


def refused(code: str, details: Any = None, message_sv: str | None = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, details=details, message_sv=message_sv)


async def payments_refusal(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome | None:
  """What every prepare refuses first: a company the door is closed to, a sandbox company (a demo visitor must not reach a real bank, and
  the sandbox teardown relies on no payment order ever existing there) and an execution date in the past."""
  door = await open_payments_door(ctx)
  if not door["ok"]:
    return refused("PAYMENTS_UNAVAILABLE", {"reason": door["reason"]})
  if await onboarding_service.is_sandbox_company(ctx.session, ctx.company_id):
    return refused("PAYMENTS_UNAVAILABLE", {"reason": "sandbox"})
  if (day := input_.get("executionDate")) and day < input_["today"]:
    return refused("VALIDATION_ERROR", {"field": "execution_date", "reason": "in_the_past"})
  return None


def rpc_refusal(ctx: OperationContext, rpc: str, result: Mapping[str, Any], codes: Mapping[str, str], fallback: str) -> OperationOutcome:
  ctx.log.warning(f"{rpc} refused", code=result.get("code"))
  return refused(codes.get(result.get("code") or "", fallback), {"rpc_code": result.get("code"), "rpc_details": result.get("details")})


async def prepare_payment_orders(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """preparePaymentOrders over `{supplierInvoiceIds, cashAccountId, executionDate, useStatedPayeeFor, today, dryRun}`: executionDate
  defaults per invoice to the due date (the banking day before it on a weekend or holiday), or today when that has passed;
  useStatedPayeeFor names the invoices where the person chose the account the invoice states over the supplier card; dryRun runs every
  check and answers the lines that would be created. Answers `{orders, skipped, warnings, replaced_draft_ids}`, where the replaced drafts
  are those of the same invoices that nobody approved, cancelled here so the person's latest choice wins."""
  session, company_id = ctx.session, ctx.company_id
  ids = list(dict.fromkeys(str(id_) for id_ in input_["supplierInvoiceIds"]))
  if not ids:
    return refused("PAYMENT_ORDERS_EMPTY_SELECTION")
  if refusal := await payments_refusal(ctx, input_):
    return refusal
  debtor = await load_debtor(session, company_id, input_["cashAccountId"])
  if not debtor["ok"]:
    return refused("PAYMENT_ORDERS_ACCOUNT_NOT_PAYABLE", {"reason": debtor["reason"]})

  async def read(sql: str, wanted: Sequence[str]) -> Sequence[Mapping[str, Any]]:
    return (await session.execute(text(sql), {"c": company_id, "ids": wanted})).mappings().all()

  invoices = {row["id"]: row for row in await read(_INVOICES, ids)}
  suppliers = {row["id"]: row for row in await read(_SUPPLIERS, sorted({row["supplier_id"] for row in invoices.values()}))}
  # An account the invoice states that nobody confirmed for the supplier (or that a person rejected) holds the invoice back, as in the
  # payment file.
  payee_holds = await load_payee_holds(session, company_id, list(invoices.values()), suppliers)

  # Open file batches and open orders are refused by create_payment_orders too; reading them here turns a whole-call refusal into a
  # per-invoice skip.
  in_open_file = {row["id"] for row in await read(_IN_OPEN_FILE, ids)}
  orders = await read(_ORDERS, ids)
  # An order the bank may have, or a person already approved, blocks the invoice. A draft nobody approved does not: it is replaced below,
  # so a second Betala via banken never fails on the first one's leftovers.
  in_open_order = {o["supplier_invoice_id"] for o in orders if o["status"] != "draft" and is_open_payment_order(o)}
  stale_drafts: dict[str, list[str]] = {}
  for order in orders:
    if order["status"] == "draft":
      stale_drafts.setdefault(order["supplier_invoice_id"], []).append(order["id"])

  # The attest policy's exclusion, and whether the company attests at all (the unattested warning; a company without an attest step has
  # none, crm#1141): the same reads the payment file makes, the second only when an invoice lacks attest.
  attest_blocked = await PAYMENT_ATTEST_GATE.blocked_invoice_ids(session, company_id, ids)
  unattested = any(not invoice["approved_at"] for invoice in invoices.values())
  options = {
    "today": input_["today"],
    "attest_blocked": attest_blocked,
    "company_attests": await PAYMENT_ATTEST_GATE.attests_supplier_invoices(session, company_id) if unattested else True,
  }
  use_stated = {str(id_) for id_ in input_.get("useStatedPayeeFor") or []}
  skipped: list[dict[str, Any]] = []
  warnings: list[dict[str, Any]] = []
  payloads: list[dict[str, Any]] = []
  # What a dry run answers per line: the payee as a label, never the raw account columns.
  lines: list[dict[str, Any]] = []
  # The other account per invoice when the card and the document disagree, for the warning text.
  alternatives: dict[str, str | None] = {}

  for id_ in ids:
    invoice = invoices.get(id_)
    supplier = suppliers.get(invoice["supplier_id"]) if invoice else None
    if invoice is None or supplier is None:
      skipped.append({"supplier_invoice_id": id_, "reason": "not_found"})
      continue
    if id_ in in_open_file and invoice["status"] != "paid":
      skipped.append({"supplier_invoice_id": id_, "reason": "in_payment_file"})
      continue
    if id_ in in_open_order:
      skipped.append({"supplier_invoice_id": id_, "reason": "already_in_payment"})
      continue
    evaluation = evaluate_invoice_for_batch({**invoice, "payee_hold": hold_for(payee_holds, id_)}, supplier, options)
    if not evaluation["eligible"]:
      skipped.append({"supplier_invoice_id": id_, "reason": evaluation["reason"]})
      continue
    payee = resolve_order_payee(invoice, supplier, use_stated_payee=id_ in use_stated)
    if not payee["ok"]:
      skipped.append({"supplier_invoice_id": id_, "reason": payee["reason"]})
      continue
    line_warnings = [w for w in evaluation["warnings"] if w in ("unattested", "ocr_invalid")]
    warnings += [{"supplier_invoice_id": id_, "code": code} for code in line_warnings]
    alternatives[id_] = format_payee_label(payee["alternative"]) if payee["alternative"] else None

    # The file calls a non-OCR reference 'invoice_number'; to the bank it is a message.
    reference_type = "ocr" if evaluation["reference"]["type"] == "ocr" else "message"
    reference = evaluation["reference"]["value"]
    # The provider takes a banking day from tomorrow on: a weekend, a Swedish holiday or today itself is refused, so the date moves to the
    # first day it will take.
    wanted = input_.get("executionDate") or evaluation["defaults"]["payment_date"]
    day = execution_date_for(wanted, input_["today"])
    if day != wanted:
      warnings.append({"supplier_invoice_id": id_, "code": "date_moved", "from": wanted, "to": day})
    account = payee["payee"]
    payloads.append(
      {
        "supplier_invoice_id": id_,
        "amount": evaluation["defaults"]["amount"],
        "currency": invoice["currency"],
        "requested_execution_date": day,
        "cash_account_id": input_["cashAccountId"],
        "debtor_snapshot": debtor["debtor"],
        "payee_type": account["type"],
        "payee_bankgiro": account.get("bankgiro"),
        "payee_plusgiro": account.get("plusgiro"),
        "payee_clearing": account.get("clearing"),
        "payee_account": account.get("account"),
        "payee_iban": None,
        "payee_bic": None,
        "payee_name": supplier["name"],
        "payee_source": payee["source"],
        "reference_type": reference_type,
        "reference": reference,
        "idempotency_key": str(uuid4()),
      }
    )
    lines.append(
      {
        "supplier_invoice_id": id_,
        "supplier_name": supplier["name"],
        "supplier_invoice_number": invoice["supplier_invoice_number"],
        "amount": evaluation["defaults"]["amount"],
        "currency": invoice["currency"],
        "requested_execution_date": day,
        "date_moved_from": wanted if day != wanted else None,
        "payee": {"type": account["type"], "label": format_payee_label(account), "source": payee["source"]},
        "reference": {"type": reference_type, "value": reference},
        "warnings": line_warnings,
        "alternative_payee": alternatives[id_],
      }
    )

  if not payloads:
    return refused("PAYMENT_ORDERS_INELIGIBLE", {"skipped": skipped})
  replaced = [draft for payload in payloads for draft in stale_drafts.get(payload["supplier_invoice_id"], [])]

  if input_.get("dryRun"):
    # Every rule above ran; only the payee_check (decided inside create_payment_orders) and the rows themselves are missing. Each line
    # carries its invoice's document, so the person checks the payment against what the supplier actually wrote before signing.
    documents = await load_invoice_document_facts(session, company_id, [line["supplier_invoice_id"] for line in lines])
    preview = {
      "cash_account_id": input_["cashAccountId"],
      "debtor": {"bank_name": debtor["debtor"]["bank_name"], "bic": debtor["debtor"]["bic"]},
      "lines": [with_invoice_document(line, documents) for line in lines],
      "skipped": skipped,
      "total_amount": sum_ore(line["amount"] for line in lines),
      "currency": lines[0]["currency"],
      "replaces_drafts": len(replaced),
      "payee_check": "decided by the database at creation; a new or changed account is confirmed by a person at approval",
    }
    return OperationOutcome(ok=True, dry_run=True, preview=preview)

  if replaced:
    await _cancel_drafts(ctx, replaced)
  result = await create_orders.create_payment_orders(session, company_id, payloads, ctx.user_id)
  if not result["ok"]:
    return rpc_refusal(ctx, "create_payment_orders", result, _RPC_CODES, "PAYMENT_ORDERS_INELIGIBLE")
  # A person confirms these accounts at approval (approve_payment_orders).
  for order in result["orders"]:
    if not (invoice_id := order["supplier_invoice_id"]):
      continue
    if order["payee_check"] == "changed":
      warnings.append({"supplier_invoice_id": invoice_id, "code": "payee_changed", "alternative_payee": alternatives.get(invoice_id)})
    elif order["payee_check"] == "new":
      warnings.append({"supplier_invoice_id": invoice_id, "code": "payee_new"})
  return OperationOutcome(ok=True, data={"orders": result["orders"], "skipped": skipped, "warnings": warnings, "replaced_draft_ids": replaced})


async def _cancel_drafts(ctx: OperationContext, order_ids: Sequence[str]) -> None:
  """The database refuses a second open order per invoice, so the stale drafts go first. Only drafts: the status filter keeps anything a
  person approved meanwhile out of reach."""
  cancelled = await ctx.session.execute(
    text("""
      UPDATE payment_orders SET status = 'cancelled', cancelled_by = :u, cancelled_at = now()
       WHERE id = ANY(CAST(CAST(:ids AS text[]) AS uuid[])) AND company_id = :c AND status = 'draft' RETURNING id
    """),
    {"u": ctx.user_id, "ids": list(order_ids), "c": ctx.company_id},
  )
  events = [
    {
      "company_id": ctx.company_id,
      "payment_order_id": id_,
      "event_type": "cancelled",
      "from_status": "draft",
      "to_status": "cancelled",
      "actor_user_id": ctx.user_id,
      "detail": {"replaced_by_new_draft": True},
    }
    for id_ in cancelled.scalars()
  ]
  if events:
    await log_payment_order_events(ctx.session, events, ctx.log)
