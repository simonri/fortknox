"""Prepare a bank payment to the skattekonto: one draft payment order that pays Skatteverket's bankgiro 5050-1055 with the company's OCR
number, from one of the company's own accounts (port of src/lib/payments/orders/prepare-skattekonto.ts).

What it pays by default is what Hem asks for (list_skattekonto_payment_due): the next charge the synced saldo does not cover, less the bank
payments already on their way. Named from a declaration (source: a momsdeklaration or an AGI, order_skattekonto_sources), it pays what that
declaration asks for, by its due date, and the synced saldo is shown, never netted. Named from a day (source due_date), it pays everything
declared due that day as one payment. The database holds one open skattekonto order per execution day: a payment for a day whose order
nobody has signed yet is added to it (the total is approved again), a day whose order is signed or at the bank refuses, and another day gets
its own order (crm#1485). A declaration paid on its own warns when another one is due the same day. The person may pay in another amount.
The day defaults to the last banking day before Skatteverket draws the charge, so the money is on the skattekonto by the due date; a day on
or after it is allowed with a warning, because Skatteverket charges interest (kostnadsränta) on what is missing.

Everything else follows the supplier payment (order_prepare): the same door, the sandbox refusal, the same debtor, and an RPC,
create_skattekonto_payment_order, that sets the payee itself. Nothing reaches the bank here: a person approves the draft and signs it with
BankID. Nothing books the debit when it arrives: the bank row is booked the normal way, against the skattekonto account.
"""

import re
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import service as agent_service
from api.bookkeeping.rows import pg_row
from api.companies.entity_type import parse_entity_type
from api.companies.org_number import read_company_org_number
from api.invoices.service import OperationOutcome
from api.money import round_ore
from api.skatteverket import service as skatteverket_service
from api.transactions.operation_context import OperationContext
from api.transactions.payments import create_orders
from api.transactions.payments.bank_days import earliest_execution_date_iso, execution_date_for
from api.transactions.payments.order_debtor import load_debtor
from api.transactions.payments.order_prepare import payments_refusal, refused, rpc_refusal
from api.transactions.payments.order_skattekonto_day import is_skattekonto_day_in_payment, read_open_skattekonto_order_on_day, skattekonto_payment_day_for
from api.transactions.payments.order_skattekonto_sources import resolve_skattekonto_due_date, resolve_skattekonto_source
from api.transactions.payments.supplier_payee import format_payee_label

SKATTEKONTO_PAYEE_NAME = "Skatteverket"
"""The name every skattekonto order carries as its payee (set by create_skattekonto_payment_order)."""

_RPC_CODES = {
  "sandbox": "PAYMENTS_UNAVAILABLE",
  "already_in_payment": "SKATTEKONTO_PAYMENT_ALREADY_IN_PAYMENT",
  "idempotency_mismatch": "PAYMENT_ORDERS_IDEMPOTENCY_MISMATCH",
  "invalid_payload": "VALIDATION_ERROR",
}


async def _executed_payment_like(session: AsyncSession, company_id: UUID, amount: Decimal, since: str) -> dict[str, Any] | None:
  """A bank payment to the skattekonto the bank executed since `since` for exactly `amount`: it may already pay the declaration. Executed
  only: an open one is the one payment at a time the day's check already holds to."""
  rows = await session.execute(
    text("""
      SELECT id, amount, executed_at FROM payment_orders
       WHERE company_id = :c AND purpose = 'skattekonto' AND status = 'executed' AND created_at >= CAST(CAST(:since AS text) AS timestamptz)
       ORDER BY created_at, id
    """),
    {"c": company_id, "since": since},
  )
  return next((pg_row({"id": row.id, "executed_at": row.executed_at}) for row in rows if round_ore(row.amount) == amount), None)


async def _same_due_date_warning(ctx: OperationContext, source: Mapping[str, Any], due: Mapping[str, Any], today: str) -> dict[str, Any] | None:
  """same_due_date_parts for a declaration paid on its own: the other declarations due the same day that ask for a payment. Advisory:
  when the other parts cannot be read the warning is left out, never the payment. (replaces_draft is always False since crm#1485: a
  same-day order nobody signed is added to, never replaced.)"""
  day = due["due_date"]
  if not day:
    return None
  try:
    async with ctx.session.begin_nested():
      resolved = await resolve_skattekonto_due_date(ctx.session, ctx.company_id, day, today, {"source": source, "due": due})
  except Exception as e:
    ctx.log.warning("skattekonto payment: same-day declarations not read", companyId=str(ctx.company_id), reason=str(e))
    return None
  if not resolved["ok"]:
    return None
  others = [c for c in resolved["combined"]["components"] if (c["source"], c["period"]) != (due["kind"], due["tax_period"])]
  if not others:
    return None
  return {
    "code": "same_due_date_parts",
    "due": day,
    "parts": others,
    "total": resolved["combined"]["total"],
    "replaces_draft": False,
    "suggested_source": {"source": "due_date", "due_date": day},
  }


async def _skattekonto_ocr(ctx: OperationContext) -> str | None:
  """The OCR number for the payment: the one Skatteverket reported with the synced saldo, else the one derived from the org number. A
  reported OCR needs no org number, so the derivation is only asked when there is none; None when neither exists."""
  session, company_id = ctx.session, ctx.company_id
  entity_type = (await session.execute(text("SELECT entity_type::text FROM companies WHERE id = :c"), {"c": company_id})).scalar_one_or_none()
  org_number = await read_company_org_number(session, company_id)
  try:
    # The form decides whether the redovisare is built from a personnummer (to_redovisare12); an unknown one raises, never defaults.
    async with session.begin_nested():
      return await skatteverket_service.resolve_skattekonto_ocr(session, company_id, org_number or "", parse_entity_type(entity_type))
  except Exception as e:
    ctx.log.warning("skattekonto payment: no OCR number", companyId=str(company_id), reason=str(e))
    return None


async def _source_warnings(
  ctx: OperationContext,
  input_source: Mapping[str, Any],
  source: Mapping[str, Any] | None,
  declarations: Sequence[Mapping[str, Any]],
  amount: Decimal,
  today: str,
) -> list[dict[str, Any]]:
  """What a payment named from declarations warns about: each one not on record as filed, a bank payment that may already have paid it, and
  the other declarations due the same day."""
  session, company_id = ctx.session, ctx.company_id
  # Several declarations in one payment: each warning names the one it is about.
  named = len(declarations) > 1

  def which(part: Mapping[str, Any]) -> dict[str, Any]:
    return {"source": part["kind"], "period": part["tax_period"]} if named else {}

  warnings: list[dict[str, Any]] = [{"code": "not_filed", **which(part)} for part in declarations if not part["filed"]]
  seen: set[str] = set()

  async def warn_if_paid(paid: Decimal, since: str, names: Mapping[str, Any]) -> None:
    order = await _executed_payment_like(session, company_id, paid, since)
    if order and order["id"] not in seen:
      seen.add(order["id"])
      warnings.append({"code": "possible_duplicate", "payment_order_id": order["id"], "executed_at": order["executed_at"], **names})

  if declarations:
    await warn_if_paid(amount, min(part["paid_from"] for part in declarations), {})
  # A declaration of the payment already paid on its own.
  for part in declarations if named else ():
    await warn_if_paid(part["declared"] if part["payable"] is None else part["payable"], part["paid_from"], which(part))
  # Only a declaration that asks for a payment is one to pay together with the others.
  if input_source["kind"] != "due_date" and source and source["payable"] is not None:
    same_day = await _same_due_date_warning(ctx, input_source, source, today)
    if same_day:
      warnings.append(same_day)
  return warnings


def _nothing_due(combined: Mapping[str, Any] | None, parts: Sequence[Mapping[str, Any]], source: Mapping[str, Any] | None) -> OperationOutcome:
  # A day with one declaration answers as that declaration does.
  only = source if combined is None else (parts[0] if len(parts) == 1 else None)
  details = None
  if only:
    details = {"reason": only["nothing_due"], "declared": only["declared"], "tax_period": only["tax_period"]}
  elif combined:
    details = {"reason": "nothing_payable" if parts else "no_declaration", "due_date": combined["due_date"], "excluded": combined["excluded"]}
  return refused("SKATTEKONTO_PAYMENT_NOTHING_DUE", details)


async def prepare_skattekonto_payment_order(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """prepareSkattekontoPaymentOrder over `{cashAccountId, amount, executionDate, source, today, dryRun}`; `source` is what
  order_skattekonto_sources.to_skattekonto_source answers. Answers `{order, warnings, replaced_draft_ids, merged_into?, source, combined?,
  balance}`: replaced_draft_ids is always empty since crm#1485; merged_into ({payment_order_id, status, amount, total}) is set when the
  amount was added to the open order of the same day, then a draft again; source is the declaration paid, when the payment was named from
  one (or pays exactly one declaration due on the day); combined only with source due_date; balance the saldo Skatteverket last reported,
  as information, never netted. The warnings:
    late (due): the payment day is on or after the day Skatteverket draws the charge;
    date_moved (from, to): the day asked for is no banking day the bank takes, so it moved to the next one;
    not_filed: the declaration paid is not on record as filed with Skatteverket;
    possible_duplicate (payment_order_id, executed_at): a bank payment to the skattekonto of the same amount was executed since the
      declaration's period, and may already pay it;
    same_due_date_parts (due, parts, total, replaces_draft, suggested_source): another declaration is due the same day as the one paid."""
  session, company_id, today = ctx.session, ctx.company_id, input_["today"]
  if refusal := await payments_refusal(ctx, input_):
    return refusal
  chosen = None if input_.get("amount") is None else round_ore(input_["amount"])
  if chosen is not None and not chosen > 0:
    return refused("VALIDATION_ERROR", {"field": "amount", "reason": "not_positive"})
  debtor = await load_debtor(session, company_id, input_["cashAccountId"])
  if not debtor["ok"]:
    return refused("PAYMENT_ORDERS_ACCOUNT_NOT_PAYABLE", {"reason": debtor["reason"]})

  # A declaration names its own amount and due date; a day names every declaration due on it, summed. Without either, what Hem asks for:
  # the next charge, the shortfall against the saldo, and the bank payments already covering part of it.
  input_source = input_.get("source")
  source: dict[str, Any] | None = None
  combined: dict[str, Any] | None = None
  parts: list[dict[str, Any]] = []
  # The declarations the payment pays, for the filing and duplicate warnings.
  declarations: list[dict[str, Any]] = []
  due: dict[str, Any] | None = None
  if input_source:
    if input_source["kind"] == "due_date":
      resolved = await resolve_skattekonto_due_date(session, company_id, input_source["dueDate"], today)
    else:
      resolved = await resolve_skattekonto_source(session, company_id, input_source, today)
    if not resolved["ok"]:
      # An AGI holding one run's totals brings its own sentence, naming the other runs (crm#1768).
      return refused(resolved["code"], resolved.get("details"), resolved.get("messageSv"))
    if input_source["kind"] == "due_date":
      combined, parts = resolved["combined"], resolved["parts"]
      declarations = [part for part in parts if part["payable"] is not None]
      # One declaration due that day asks for a payment: the payment is that declaration's, exactly as if it were named on its own.
      source = declarations[0] if len(declarations) == 1 else None
      amount, due_date = (combined["total"] if combined["total"] > 0 else None), combined["due_date"]
    else:
      source = resolved["due"]
      declarations = [source]
      amount, due_date = source["payable"], source["due_date"]
  else:
    due = await agent_service.list_skattekonto_payment_due(session, company_id, today)
    amount, due_date = (due["amount"], due["due"]) if due else (None, None)
  amount = amount if chosen is None else chosen
  if amount is None:
    return _nothing_due(combined, parts, source)

  ocr = (due["ocr"] if due else None) or await _skattekonto_ocr(ctx)
  if not ocr:
    return refused("SKATTEKONTO_PAYMENT_OCR_MISSING")

  # The bank takes a banking day from tomorrow on. By default the money leaves the banking day before Skatteverket draws, so it is on the
  # skattekonto by the due date; without a charge to pay towards, the earliest day the bank takes.
  wanted = input_.get("executionDate")
  if wanted:
    day = execution_date_for(wanted, today)
  else:
    day = skattekonto_payment_day_for(due_date, today) if due_date else execution_date_for(earliest_execution_date_iso(today), today)
  warnings: list[dict[str, Any]] = []
  if wanted and day != wanted:
    warnings.append({"code": "date_moved", "from": wanted, "to": day})
  if due_date and day >= due_date:
    warnings.append({"code": "late", "due": due_date})

  # One open skattekonto payment per execution day (crm#1485). The day's order nobody signed yet (a draft, or approved and not claimed for
  # signing) takes this payment as an addition, approved again as a whole; signed or at the bank, the day is in payment.
  same_day = await read_open_skattekonto_order_on_day(session, company_id, day)
  if same_day and is_skattekonto_day_in_payment(same_day):
    details = {"payment_order_id": str(same_day["id"]), "status": same_day["status"], "requested_execution_date": day}
    return refused("SKATTEKONTO_PAYMENT_ALREADY_IN_PAYMENT", details)
  balance = None
  if input_source:
    warnings += await _source_warnings(ctx, input_source, source, declarations, amount, today)
    if reported := await skatteverket_service.read_reported_skattekonto_saldo(session, company_id):
      balance = {"saldo": round_ore(reported["saldo"]), "fetched_at": reported["fetched_at"]}

  answered = {"source": source, **({"combined": combined} if combined else {}), "balance": balance}
  if input_.get("dryRun"):
    bankgiro = re.sub(r"[^0-9]", "", skatteverket_service.SKATTEKONTO_BANKGIRO)
    merges_into = same_day and {
      "payment_order_id": str(same_day["id"]),
      "status": same_day["status"],
      "amount": round_ore(same_day["amount"]),
      "total": round_ore(same_day["amount"] + amount),
    }
    preview = {
      "cash_account_id": input_["cashAccountId"],
      "debtor": {"bank_name": debtor["debtor"]["bank_name"], "bic": debtor["debtor"]["bic"]},
      "amount": amount,
      "currency": debtor["debtor"]["currency"],
      "requested_execution_date": day,
      "date_moved_from": wanted if wanted and day != wanted else None,
      "due": {"date": due["due"], "charge": due["charge"], "balance": due["balance"], "amount": due["amount"]} if due else None,
      "payee": {"type": "bankgiro", "label": format_payee_label({"type": "bankgiro", "bankgiro": bankgiro}), "name": SKATTEKONTO_PAYEE_NAME},
      "reference": {"type": "ocr", "value": ocr},
      "warnings": warnings,
      "replaces_drafts": 0,
      **({"merges_into": merges_into} if merges_into else {}),
      **answered,
    }
    return OperationOutcome(ok=True, dry_run=True, preview=preview)

  result = await create_orders.create_skattekonto_payment_order(
    session, company_id, input_["cashAccountId"], debtor["debtor"], amount, day, ocr, str(uuid4()), ctx.user_id
  )
  if not result["ok"]:
    return rpc_refusal(ctx, "create_skattekonto_payment_order", result, _RPC_CODES, "UNKNOWN_ERROR")
  order = result["order"]
  merged = {}
  if added := result.get("merged"):
    merged["merged_into"] = {
      "payment_order_id": order["id"],
      "status": order["status"],
      "amount": round_ore(added["previous_amount"]),
      "total": round_ore(order["amount"]),
    }
  return OperationOutcome(ok=True, data={"order": order, "warnings": warnings, "replaced_draft_ids": [], **merged, **answered})
