"""The human steps of a payment order around BankID (port of src/lib/payments/orders/lifecycle.ts): approve (attest), un-approve (back
to draft to edit), cancel, and resolve an order the bank cannot settle, with the resolve_payment_order RPC.

Every step is a compare-and-set on the current status, after the door has established a non-viewer member. The database trigger
re-checks the move, so a race ends in a refusal, never in a skipped step. Inputs are the TS's camelCase objects as mappings.
"""

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.common.dates import today_iso_stockholm
from api.invoices.service import OperationOutcome
from api.supplier_invoices.rpc_common import RpcRaise
from api.transactions.operation_context import OperationContext
from api.transactions.payments import initiation_provider
from api.transactions.payments.bank_days import execution_date_for
from api.transactions.payments.initiation_provider import (
  PAYMENT_NOT_FOUND,
  PaymentCancelResult,
  PaymentInitiationProvider,
  PaymentPartyContext,
  PaymentProviderError,
  ProviderPaymentState,
)
from api.transactions.payments.order_apply_state import apply_provider_state
from api.transactions.payments.order_events import log_payment_order_events
from api.transactions.payments.order_party import build_party_context
from api.transactions.payments.order_skattekonto_day import day_taken_refusal, is_day_taken_error, skattekonto_day_refusal
from api.transactions.payments.order_status import BANK_HELD_PAYMENT_ORDER_STATUSES, SIGNING_FINISHED_BATCH_STATUSES

# What a person is told when the bank answered a cancel with anything but a confirmation.
_CANCEL_ANSWER_CODES = {
  "needs_authorisation": "PAYMENT_CANCEL_NEEDS_SIGNING",
  "too_late": "PAYMENT_CANCEL_TOO_LATE",
  "not_cancelled": "PAYMENT_CANCEL_NOT_CONFIRMED",
}

# Bank statuses that end a payment unpaid: after a cancel the bank did not confirm, an order the bank's own status read puts here
# follows it at once.
_CLOSED_UNPAID = frozenset({"cancelled", "rejected", "failed"})

RELEASE_UNSIGNED_AFTER_MINUTES = 30
"""How long after the last BankID start an unsigned payment the bank will not cancel may be released here: twice the life of the bank's
own signing link (15 minutes) and past the status sync giving up on the signing (ABANDONED_SIGNING_MINUTES), so no BankID of it can
still finish."""

_RESOLVE_CODES = {
  "invalid_payload": "VALIDATION_ERROR",
  "not_found": "PAYMENT_ORDER_NOT_FOUND",
  "not_resolvable": "PAYMENT_ORDER_NOT_RESOLVABLE",
  "payment_not_found": "PAYMENT_ORDER_PAYMENT_NOT_FOUND",
  "payment_mismatch": "PAYMENT_ORDER_PAYMENT_MISMATCH",
}


def _refused(code: str, details: Any = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, details=details)


async def _load_orders(ctx: OperationContext, order_ids: Sequence[UUID | str]) -> list[dict[str, Any]]:
  rows = await ctx.session.execute(
    text("SELECT * FROM payment_orders WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[]))"),
    {"c": ctx.company_id, "ids": [str(id_) for id_ in order_ids]},
  )
  return [{**row, "requested_execution_date": row["requested_execution_date"].isoformat()} for row in rows.mappings()]


async def _load_order(ctx: OperationContext, order_id: UUID | str) -> dict[str, Any] | None:
  return next(iter(await _load_orders(ctx, [order_id])), None)


def bank_day_for(requested: str | None, today: str) -> str | None:
  """bankDayFor: the banking day an order gets for the date it carries: never earlier than the first banking day after today, which is
  the earliest the provider takes."""
  return execution_date_for(requested, today) if requested else None


# ── approve and un-approve ──────────────────────────────────────────────────────────────────────────────────────


async def approve_payment_orders(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """approvePaymentOrders over `{orderIds, confirmedPayeeInvoiceIds, today}`: attest drafts, answering `{approved}`. An order to an
  account no person has confirmed for the supplier ('new') or that differs from the supplier card ('changed') needs that invoice named
  in confirmedPayeeInvoiceIds: one confirmation per invoice, never one flag for a whole selection."""
  session = ctx.session
  ids = list(dict.fromkeys(str(id_) for id_ in input_["orderIds"]))
  if not ids:
    return _refused("PAYMENT_ORDERS_EMPTY_SELECTION")
  orders = await _load_orders(ctx, ids)
  if len(orders) != len(ids):
    return _refused("PAYMENT_ORDER_NOT_FOUND")
  if not_draft := [o for o in orders if o["status"] != "draft"]:
    return _refused("PAYMENT_ORDERS_WRONG_STATUS", {"orders": [{"id": str(o["id"]), "status": o["status"]} for o in not_draft]})
  confirmed = {str(id_) for id_ in input_.get("confirmedPayeeInvoiceIds") or []}
  needs_confirmation = {o["id"]: o["payee_check"] for o in orders if o["payee_check"] in ("changed", "new")}
  unconfirmed = [o for o in orders if o["id"] in needs_confirmation and (not o["supplier_invoice_id"] or str(o["supplier_invoice_id"]) not in confirmed)]
  if unconfirmed:
    return _refused(
      "PAYMENT_ORDERS_PAYEE_CONFIRMATION_REQUIRED",
      {
        "orders": [
          {
            "id": str(o["id"]),
            "supplier_invoice_id": None if o["supplier_invoice_id"] is None else str(o["supplier_invoice_id"]),
            "payee_check": o["payee_check"],
          }
          for o in unconfirmed
        ]
      },
    )

  now = datetime.now(UTC)
  # A draft may still carry a day the bank cannot pay on (a weekend, a holiday, a day that has passed since it was prepared): it moves to
  # the next banking day here, while the instruction can still change, and the event says so.
  today = input_.get("today") or today_iso_stockholm()
  moves = [(o, to) for o in orders if (to := bank_day_for(o["requested_execution_date"], today)) and to != o["requested_execution_date"]]
  # A skattekonto draft moving onto a day that already has an open skattekonto order is refused before anything is written (crm#1485).
  if day_taken := await skattekonto_day_refusal(session, ctx.company_id, moves):
    return day_taken
  moved: dict[UUID, dict[str, str]] = {}
  for order, to in moves:
    try:
      async with session.begin_nested():
        await session.execute(
          text("UPDATE payment_orders SET requested_execution_date = CAST(CAST(:day AS text) AS date) WHERE company_id = :c AND id = :id AND status = 'draft'"),
          {"day": to, "c": ctx.company_id, "id": order["id"]},
        )
    except DBAPIError as e:
      # Another order took the day after the check above.
      if order["purpose"] == "skattekonto" and is_day_taken_error(e):
        return day_taken_refusal(order["id"], to, None)
      raise
    moved[order["id"]] = {"date_moved_from": order["requested_execution_date"], "date_moved_to": to}
  approved = (
    (
      await session.execute(
        text("""
          UPDATE payment_orders SET status = 'approved', approved_by = :u, approved_at = :now
           WHERE company_id = :c AND status = 'draft' AND id = ANY(CAST(:ids AS uuid[])) RETURNING id
        """),
        {"u": ctx.user_id, "now": now, "c": ctx.company_id, "ids": ids},
      )
    )
    .scalars()
    .all()
  )
  await log_payment_order_events(
    session,
    [
      {
        "company_id": ctx.company_id,
        "payment_order_id": id_,
        "event_type": "approved",
        "from_status": "draft",
        "to_status": "approved",
        "actor_user_id": ctx.user_id,
        "detail": {**({"confirmed_payee": needs_confirmation[id_]} if id_ in needs_confirmation else {}), **moved.get(id_, {})},
      }
      for id_ in approved
    ],
    ctx.log,
  )
  data = {"approved": [str(id_) for id_ in approved]}
  return OperationOutcome(ok=True, data=data) if len(approved) == len(ids) else _refused("PAYMENT_ORDERS_WRONG_STATUS", data)


async def unapprove_payment_orders(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """unapprovePaymentOrders over `{orderIds}`: `{unapproved}`."""
  ids = list(dict.fromkeys(str(id_) for id_ in input_["orderIds"]))
  if not ids:
    return _refused("PAYMENT_ORDERS_EMPTY_SELECTION")
  unapproved = (
    (
      await ctx.session.execute(
        text("""
          UPDATE payment_orders SET status = 'draft', approved_by = NULL, approved_at = NULL
           WHERE company_id = :c AND status = 'approved' AND id = ANY(CAST(:ids AS uuid[])) RETURNING id
        """),
        {"c": ctx.company_id, "ids": ids},
      )
    )
    .scalars()
    .all()
  )
  await log_payment_order_events(
    ctx.session,
    [
      {
        "company_id": ctx.company_id,
        "payment_order_id": id_,
        "event_type": "unapproved",
        "from_status": "approved",
        "to_status": "draft",
        "actor_user_id": ctx.user_id,
      }
      for id_ in unapproved
    ],
    ctx.log,
  )
  data = {"unapproved": [str(id_) for id_ in unapproved]}
  return OperationOutcome(ok=True, data=data) if len(unapproved) == len(ids) else _refused("PAYMENT_ORDERS_WRONG_STATUS", data)


# ── cancel ──────────────────────────────────────────────────────────────────────────────────────────────────────


async def _read_signing(ctx: OperationContext, order: Mapping[str, Any]) -> dict[str, Any] | None:
  """The signing an order's payment was last offered in (status, signing_started_at, signed_at), as a refused cancel reads it; None
  without one, or when it cannot be read."""
  if not order["batch_id"]:
    return None
  try:
    async with ctx.session.begin_nested():
      row = (
        (
          await ctx.session.execute(
            text("SELECT status, signing_started_at, signed_at FROM payment_order_batches WHERE company_id = :c AND id = :id"),
            {"c": ctx.company_id, "id": order["batch_id"]},
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError:
    return None
  return dict(row) if row else None


def _refused_while_unsigned(order: Mapping[str, Any], answer: PaymentCancelResult, signing: Mapping[str, Any] | None) -> bool:
  """A cancel the bank refused as too late for a payment nobody signed: the bank reports it unsigned (PaymentCancelResult.unsigned) and
  no signing of it has finished here (submitted, or awaiting_signature in a signing still open). A bank may refuse to cancel such a
  payment while a BankID for it is open (crm#1282: 405 with RCVD): nothing was paid, and nothing is paid unless someone signs it, so
  "too late" would be wrong. A signing that finished while the bank still answers RCVD is signed (is_bank_confirming), and a refusal
  then stays too late, as it does when the signing cannot be read."""
  if answer["outcome"] != "too_late" or answer.get("unsigned") is not True:
    return False
  if order["status"] == "submitted":
    return True
  if order["status"] != "awaiting_signature" or not order["batch_id"] or signing is None:
    return False
  return signing["status"] not in SIGNING_FINISHED_BATCH_STATUSES


def _no_signature_here(order: Mapping[str, Any], signing: Mapping[str, Any] | None) -> bool:
  """No signature of the order finished here: it never left 'submitted', or its signing is neither finished nor signed. An order whose
  BankID finished while the bank still answers RCVD (is_bank_confirming) is signed."""
  if order["signed_at"]:
    return False
  if order["status"] == "submitted":
    return True
  if order["status"] != "awaiting_signature" or not order["batch_id"] or signing is None:
    return False
  return not signing["signed_at"] and signing["status"] not in SIGNING_FINISHED_BATCH_STATUSES


def is_releasable_unsigned(order: Mapping[str, Any], signing: Mapping[str, Any] | None, answer: PaymentCancelResult, now: datetime) -> bool:
  """isReleasableUnsigned: whether a person may let go here of an order whose payment the bank holds unsigned and refuses to cancel
  (crm#1282: Danske Bank takes neither a cancel nor a new signing of a started payment through its API, so the payment stays RCVD for
  good). The bank said so in this very answer (too late, unsigned), or in its status read after a cancel it refused with an error or
  wants signed; the order never got past 'submitted' (an accepted order never comes back to it), has no signature and no create in
  doubt; its signing is neither open nor finished; and its last BankID started at least RELEASE_UNSIGNED_AFTER_MINUTES ago. No
  signature, no money: the bank executes nothing unsigned. Never an order that was signed or accepted."""
  if answer["outcome"] != "too_late" or answer.get("unsigned") is not True:
    return False
  if order["status"] != "submitted" or not order["provider_payment_id"]:
    return False
  if order["outcome_unknown_at"] or order["create_started_at"] or order["signed_at"] or order["executed_at"]:
    return False
  if order["batch_id"]:
    if signing is None or signing["signed_at"]:
      return False
    if signing["status"] == "awaiting_signature" or signing["status"] in SIGNING_FINISHED_BATCH_STATUSES:
      return False
  starts = [at for at in (signing["signing_started_at"] if signing else None, order["submitted_at"]) if at]
  return bool(starts) and now - max(starts) >= timedelta(minutes=RELEASE_UNSIGNED_AFTER_MINUTES)


async def _read_bank_state(
  ctx: OperationContext, provider: PaymentInitiationProvider, party: PaymentPartyContext, order: Mapping[str, Any]
) -> ProviderPaymentState | None:
  """The payment as the bank reports it now; None when it cannot be read (the status sync reads it again)."""
  try:
    return await provider.get_payment_state(party, order["provider_payment_id"], _product(order))
  except Exception as e:
    code = e.code if isinstance(e, PaymentProviderError) else "UNEXPECTED_ERROR"
    ctx.log.warning("payment status read after an unconfirmed cancel failed", orderId=str(order["id"]), code=code)
    return None


def _product(order: Mapping[str, Any]) -> str:
  product = order["provider_payment_product"]
  return "domestic" if product is None else product


def _provider_failure(error: BaseException) -> tuple[str, str]:
  """providerFailure: the refusal's code and the provider's."""
  if not isinstance(error, PaymentProviderError):
    return "PAYMENT_PROVIDER_REFUSED", "UNEXPECTED_ERROR"
  return ("PAYMENT_PROVIDER_UNAVAILABLE" if error.retryable or error.outcome_unknown else "PAYMENT_PROVIDER_REFUSED"), error.code


def _bank_signer(input_: Mapping[str, Any]) -> dict[str, Any]:
  """The person's request behind a call to the bank. The PSU-ID the payment was created with leads (several banks require it on a
  cancel), so no number is typed."""
  signer = input_.get("signer") or {}
  return {"personalNumber": None, "ipAddress": signer.get("ipAddress"), "userAgent": signer.get("userAgent")}


class _Cancel:
  """One cancelPaymentOrder call: the order it read, and the writes its answers share."""

  def __init__(self, ctx: OperationContext, order: dict[str, Any], input_: Mapping[str, Any]) -> None:
    self.ctx, self.session, self.order, self.input = ctx, ctx.session, order, input_

  async def log(self, event_type: str, **fields: Any) -> None:
    event = {"company_id": self.ctx.company_id, "payment_order_id": self.order["id"], "event_type": event_type, "from_status": self.order["status"]}
    await log_payment_order_events(self.session, [{**event, "actor_user_id": self.ctx.user_id, **fields}], self.ctx.log)

  async def _update(self, provider_status: str | None, only_this_payment: bool) -> bool:
    now = datetime.now(UTC)
    changes: dict[str, Any] = {"status": "cancelled", "cancelled_by": self.ctx.user_id, "cancelled_at": now}
    if provider_status is not None:
      changes["provider_status"] = provider_status
    if provider_status:
      changes["provider_status_at"] = now
    params = {**changes, "order_id": self.order["id"], "company_id": self.ctx.company_id, "read_status": self.order["status"]}
    where = "id = :order_id AND company_id = :company_id AND status = :read_status"
    if only_this_payment:
      where += " AND provider_payment_id = :payment_id"
      params["payment_id"] = self.order["provider_payment_id"]
    assignments = ", ".join(f"{column} = :{column}" for column in changes)
    async with self.session.begin_nested():
      return len((await self.session.execute(text(f"UPDATE payment_orders SET {assignments} WHERE {where} RETURNING id"), params)).all()) == 1

  async def mark(self, provider_status: str | None = None, *, bank: bool = True, release: Mapping[str, Any] | None = None) -> bool:
    """`bank`: the bank was asked. `release`: the detail of an unsigned payment let go here although the bank refused the cancel
    (is_releasable_unsigned); only while the order is still that payment."""
    confirmed = bank and release is None
    try:
      try:
        done = await self._update(provider_status, release is not None)
      except DBAPIError:
        if not confirmed:
          raise
        # After the bank confirmed the cancel the order must follow: one more try.
        done = await self._update(provider_status, False)
    except DBAPIError as e:
      if confirmed:
        self.ctx.log.error(  # noqa: TRY400 - logged as the TS log.error did
          "bank cancelled a payment but its order could not be cancelled",
          message=pg_error_message(e),
          orderId=str(self.order["id"]),
          providerPaymentId=self.order["provider_payment_id"],
        )
      raise
    if done:
      detail = {"provider_payment_id": self.order["provider_payment_id"], **(release or {})} if bank else {}
      await self.log("cancelled", to_status="cancelled", provider_status=provider_status, detail=detail)
    return done

  async def release_or_refuse(self, signing: Mapping[str, Any] | None, answer: PaymentCancelResult, extra: Mapping[str, Any] | None = None) -> OperationOutcome:
    """A payment the bank holds unsigned and refused to cancel (_refused_while_unsigned, or a refusal the bank's status read showed
    unsigned): released here on request when is_releasable_unsigned allows it, otherwise refused with whether it may be. `extra`: what
    the bank's refusal said, on the event and the refusal."""
    extra = extra or {}
    releasable = is_releasable_unsigned(self.order, signing, answer, datetime.now(UTC))
    if releasable and self.input.get("releaseUnsigned"):
      done = await self.mark(answer["providerStatus"], release={"reason": "UNSIGNED_AT_BANK_NOT_CANCELLABLE", "released_unsigned": True, **extra})
      if done:
        self.ctx.log.info("unsigned bank payment released here after the bank refused its cancel", orderId=str(self.order["id"]))
      return OperationOutcome(ok=True, data={"cancelled": done, "status": "cancelled" if done else self.order["status"], "released_unsigned": done})
    return _refused(
      "PAYMENT_CANCEL_UNSIGNED_REFUSED",
      {"payment_order_id": str(self.order["id"]), "provider_status": answer["providerStatus"], "releasable": releasable, **extra},
    )

  async def follow_closed(self, state: ProviderPaymentState | None) -> OperationOutcome | None:
    """The order follows a payment the bank closed unpaid, applied as the status sync applies it (apply_provider_state, forward only):
    it closes on the bank's word, never on ours."""
    if state is None or state["status"] not in _CLOSED_UNPAID:
      return None
    next_ = await apply_provider_state(self.session, self.order, state, self.ctx.user_id, self.ctx.log)
    return OperationOutcome(ok=True, data={"cancelled": next_ == "cancelled", "status": next_}) if next_ in _CLOSED_UNPAID else None

  async def refuse_unsigned_read(self, state: ProviderPaymentState, extra: Mapping[str, Any]) -> OperationOutcome | None:
    """The unsigned refusal of a payment the bank's status read shows unsigned, when no signature of it finished here."""
    # Read after the bank answered, so a signing started meanwhile counts.
    signing = await _read_signing(self.ctx, self.order)
    if not _no_signature_here(self.order, signing):
      return None
    return await self.release_or_refuse(signing, {"outcome": "too_late", "providerStatus": state["providerStatus"], "unsigned": True}, extra)

  async def bank_refused(self, provider: PaymentInitiationProvider, party: PaymentPartyContext, provider_code: str) -> OperationOutcome:
    """The bank refused the cancel with an error, not an answer (crm#1757: a payment never signed, RCVD at the bank, could never be
    cancelled, and the person was told the bank did not accept the payment). The error says nothing of the payment, so it is read once,
    as after a cancel the bank did not confirm: one the bank closed unpaid closes here, and one it holds unsigned with no signature
    finished here is the unsigned refusal (crm#1282). Anything else stays as it is, never cancelled on our word."""
    payment_id = self.order["provider_payment_id"]
    await self.log(
      "error",
      detail={"code": "BANK_CANCEL_NOT_CONFIRMED", "answer": "refused", "provider_code": provider_code, "provider_payment_id": payment_id},
    )
    state = await _read_bank_state(self.ctx, provider, party, self.order)
    if closed := await self.follow_closed(state):
      return closed
    if state is not None and state["status"] == "submitted" and (refusal := await self.refuse_unsigned_read(state, {"provider_code": provider_code})):
      return refusal
    return _refused(
      "PAYMENT_CANCEL_NOT_CONFIRMED",
      {"payment_order_id": str(self.order["id"]), "provider_status": state["providerStatus"] if state else None, "provider_code": provider_code},
    )

  async def bank_answered_no(self, provider: PaymentInitiationProvider, party: PaymentPartyContext, answer: PaymentCancelResult) -> OperationOutcome:
    outcome = answer["outcome"]
    await self.log(
      "error",
      provider_status=answer["providerStatus"],
      detail={"code": "BANK_CANCEL_NOT_CONFIRMED", "answer": outcome, "provider_payment_id": self.order["provider_payment_id"]},
    )
    if outcome in ("needs_authorisation", "not_cancelled"):
      # The payment itself, read once (crm#1699). Every unsigned payment whose cancel a bank answered "not cancelled" so far was
      # cancelled or rejected by the bank within minutes (often by the cancel asked a moment earlier), and only the 15-minute status
      # sync picked that up: until then the person was told to look in an online bank that does not show unsigned payments.
      state = await _read_bank_state(self.ctx, provider, party, self.order)
      if closed := await self.follow_closed(state):
        return closed
      # The bank says, in this read, that it holds the payment unsigned (its 'submitted': RCVD or PDNG), and no signature of it
      # finished here: nothing is paid unless someone signs it.
      if state is not None and state["status"] == "submitted":
        if outcome == "needs_authorisation":
          # The bank waits for a signed cancel, which is not offered here, and cancels nothing by itself (a payment answered this way
          # stayed RCVD for weeks, through every retry): no status sync ever closes it, so it is the unsigned refusal, released here
          # as crm#1282 allows.
          if refusal := await self.refuse_unsigned_read(state, {"answer": outcome}):
            return refusal
        elif _no_signature_here(self.order, await _read_signing(self.ctx, self.order) if self.order["status"] == "awaiting_signature" else None):
          # Not cancelled, with nothing asked of the person: the status sync applies the bank's cancel when it comes.
          return _refused("PAYMENT_CANCEL_PENDING_UNSIGNED", {"payment_order_id": str(self.order["id"]), "provider_status": state["providerStatus"]})
    # Read after the bank answered, so a signing started meanwhile counts.
    signing = await _read_signing(self.ctx, self.order) if outcome == "too_late" and answer.get("unsigned") is True else None
    if not _refused_while_unsigned(self.order, answer, signing):
      return _refused(_CANCEL_ANSWER_CODES[outcome], {"payment_order_id": str(self.order["id"]), "provider_status": answer["providerStatus"]})
    return await self.release_or_refuse(signing, answer)


async def cancel_payment_order(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """cancelPaymentOrder over `{orderId, signer: {ipAddress, userAgent}, dryRun, releaseUnsigned}`: `{cancelled, status}`, with
  `released_unsigned` for a payment let go here.

  Before the bank has the order (draft, approved) it is cancelled here; after that the bank is asked first, and the order is cancelled
  only when the bank confirms (PaymentCancelResult 'cancelled'). An executed payment cannot be cancelled. `dryRun` runs the checks and
  says what a cancel would do (and whether the bank is asked) without writing or asking.

  A claimed order without a payment id is not cancelled here: its create is on its way to the bank (it ends by itself,
  PAYMENT_ORDER_CREATE_IN_PROGRESS), or its outcome is unknown, which only a person resolves (resolve_order) after checking the online
  bank.

  A payment the bank holds unsigned and refuses to cancel is refused with PAYMENT_CANCEL_UNSIGNED_REFUSED and details.releasable
  (is_releasable_unsigned). When releasable, the person may ask again with releaseUnsigned: the bank is asked once more, and on the
  same answer the order is cancelled here (crm#1282). The bank keeps an unsigned payment it never executes; the invoice is free for a
  new payment. A bank that refuses the cancel with an error instead of an answer says nothing of the payment: it is read once, and the
  same holds when the bank reports it unsigned (crm#1757). So does a bank that wants the cancel signed (needs_authorisation) while its
  read shows the payment unsigned."""
  order = await _load_order(ctx, input_["orderId"])
  if order is None:
    return _refused("PAYMENT_ORDER_NOT_FOUND")
  order_id, status, dry_run = str(order["id"]), order["status"], bool(input_.get("dryRun"))
  cancel = _Cancel(ctx, order, input_)

  def preview(at_bank: bool) -> OperationOutcome:
    return OperationOutcome(ok=True, dry_run=True, preview={"payment_order_id": order_id, "status": status, "at_bank": at_bank, "bank_asked": at_bank})

  if status in ("draft", "approved"):
    if dry_run:
      return preview(at_bank=False)
    if await cancel.mark(bank=False):
      return OperationOutcome(ok=True, data={"cancelled": True, "status": "cancelled"})
    return _refused("PAYMENT_ORDERS_WRONG_STATUS")
  if status == "submitted" and not order["provider_payment_id"]:
    if order["outcome_unknown_at"]:
      return _refused("PAYMENT_CANCEL_CONFIRMATION_REQUIRED", {"payment_order_id": order_id, "outcome_unknown": True})
    return _refused("PAYMENT_ORDER_CREATE_IN_PROGRESS", {"payment_order_id": order_id})
  if status not in BANK_HELD_PAYMENT_ORDER_STATUSES or not order["provider_payment_id"]:
    return _refused("PAYMENT_ORDERS_WRONG_STATUS", {"status": status})

  provider = await initiation_provider.get_payment_initiation_provider(ctx.company_id)
  if provider is None:
    return _refused("PAYMENTS_UNAVAILABLE")
  if dry_run:
    # The bank is asked only on the real run: a preview never cancels anything.
    return preview(at_bank=True)
  built = await build_party_context(ctx, order, _bank_signer(input_), batch_id=order["batch_id"], unattended=not input_.get("signer"))
  if not built["ok"]:
    outcome: OperationOutcome = built["outcome"]
    return outcome
  party: PaymentPartyContext = built["ctx"]
  await cancel.log("cancel_requested")
  # The request is on the order's history before the bank is asked, whatever becomes of this call.
  if not ctx.session.in_nested_transaction():
    await ctx.session.commit()
  try:
    answer = await provider.cancel_payment(party, order["provider_payment_id"], _product(order))
  except Exception as e:
    code, provider_code = _provider_failure(e)
    ctx.log.warning("bank payment cancel failed", orderId=order_id, code=provider_code)
    # The bank could not be reached, or its answer was lost: nothing more is known now.
    if code != "PAYMENT_PROVIDER_REFUSED":
      return _refused(code, {"provider_code": provider_code})
    return await cancel.bank_refused(provider, party, provider_code)
  if answer["outcome"] != "cancelled":
    return await cancel.bank_answered_no(provider, party, answer)
  done = await cancel.mark(answer["providerStatus"])
  if not done:
    ctx.log.error("bank cancelled a payment but its order had moved on", orderId=order_id, providerPaymentId=order["provider_payment_id"])
  return OperationOutcome(ok=True, data={"cancelled": done, "status": "cancelled" if done else status})


# ── resolve ─────────────────────────────────────────────────────────────────────────────────────────────────────


async def resolve_order(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """resolvePaymentOrder over `{orderId, resolution, supplierInvoicePaymentId, signer}`: `{status}`. A person settles an order the bank
  cannot settle (resolve_payment_order): one whose bank outcome is unknown, or one stranded with a payment id the bank no longer knows
  or cannot be asked about. Only the session route calls this, behind MFA; there is no machine door, so an agent never resolves an
  order.

  not_at_bank: the payment never reached the bank or is no longer there. For an order with a payment id the bank is asked first, and
  only its "not found", or no provider to ask, lets this through.
  paid: the bank paid it; the person names the payment row on the invoice that booked it (an outcome-unknown order paid in the online
  bank, a stranded payment whose debit was matched by hand)."""
  order = await _load_order(ctx, input_["orderId"])
  if order is None:
    return _refused("PAYMENT_ORDER_NOT_FOUND")
  order_id, resolution = str(order["id"]), input_["resolution"]
  # A claimed order without a payment id whose create has not ended: on its way to the bank, or never started.
  if order["status"] == "submitted" and not order["provider_payment_id"] and not order["outcome_unknown_at"]:
    return _refused("PAYMENT_ORDER_CREATE_IN_PROGRESS", {"payment_order_id": order_id})

  bank_answer: str | None = None
  if resolution == "not_at_bank" and order["provider_payment_id"]:
    provider = await initiation_provider.get_payment_initiation_provider(ctx.company_id)
    if provider is None:
      bank_answer = "no_provider"
    else:
      built = await build_party_context(ctx, order, _bank_signer(input_), batch_id=order["batch_id"], unattended=not input_.get("signer"))
      if not built["ok"]:
        outcome: OperationOutcome = built["outcome"]
        return outcome
      try:
        await provider.get_payment_state(built["ctx"], order["provider_payment_id"], _product(order))
      except Exception as e:
        if not (isinstance(e, PaymentProviderError) and e.code == PAYMENT_NOT_FOUND):
          code, provider_code = _provider_failure(e)
          return _refused(code, {"provider_code": provider_code})
        bank_answer = "not_found"
      else:
        # The bank knows the payment: it is cancelled there, never by a person's word.
        return _refused("PAYMENT_ORDER_AT_BANK", {"payment_order_id": order_id})

  result = await resolve_payment_order(ctx.session, ctx.company_id, order["id"], resolution, ctx.user_id, bank_answer, input_.get("supplierInvoicePaymentId"))
  if not result["ok"]:
    return _refused(
      _RESOLVE_CODES.get(result["code"], "PAYMENT_ORDERS_WRONG_STATUS"), {"resolve_code": result["code"], "resolve_details": result.get("details")}
    )
  return OperationOutcome(ok=True, data={"status": result["status"]})


async def resolve_payment_order(
  session: AsyncSession,
  company_id: UUID,
  order_id: UUID,
  resolution: str,
  user_id: UUID,
  bank_answer: str | None = None,
  supplier_invoice_payment_id: UUID | str | None = None,
) -> dict[str, Any]:
  """The `resolve_payment_order(p_company_id, p_order_id, p_resolution, p_user_id, p_bank_answer, p_supplier_invoice_payment_id)` RPC:
  `{ok, status}` (cancelled for not_at_bank, executed for paid), or `{ok: False, code, details}` (invalid_payload, not_found,
  not_resolvable, payment_not_found, payment_mismatch). Raises 42501 for a caller without a write role."""
  async with session.begin_nested():
    return await _resolve(session, {"c": company_id, "id": order_id, "u": user_id}, resolution, bank_answer, supplier_invoice_payment_id)


def _unresolved(code: str, details: Any) -> dict[str, Any]:
  return {"ok": False, "code": code, "details": details}


async def _resolve(
  session: AsyncSession, ids: dict[str, UUID], resolution: str, bank_answer: str | None, supplier_invoice_payment_id: UUID | str | None
) -> dict[str, Any]:
  role = (await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), ids)).scalar_one_or_none()
  if role not in ("owner", "admin", "member"):
    raise RpcRaise(f"unauthorized: caller has no write role in company {ids['c']}", "42501")
  if resolution not in ("not_at_bank", "paid") or (resolution == "paid" and supplier_invoice_payment_id is None):
    return _unresolved("invalid_payload", "resolution not_at_bank, or paid with a payment row")

  # The invoice before the order (the claim's lock order).
  await session.execute(
    text("""
      SELECT si.id FROM supplier_invoices si
       WHERE si.company_id = :c AND si.id = (SELECT po.supplier_invoice_id FROM payment_orders po WHERE po.id = :id AND po.company_id = :c)
         FOR UPDATE
    """),
    ids,
  )
  order = (
    (
      await session.execute(
        text("""
          SELECT status, provider_payment_id, outcome_unknown_at, supplier_invoice_id, supplier_invoice_payment_id, amount
            FROM payment_orders WHERE id = :id AND company_id = :c FOR UPDATE
        """),
        ids,
      )
    )
    .mappings()
    .one_or_none()
  )
  if order is None:
    return _unresolved("not_found", str(ids["id"]))
  status, at_bank, unknown = order["status"], order["provider_payment_id"] is not None, order["outcome_unknown_at"] is not None
  not_resolvable = _unresolved("not_resolvable", {"status": status, "has_payment_id": at_bank, "outcome_unknown": unknown})

  if resolution == "not_at_bank":
    if status == "submitted" and not at_bank and unknown:
      answer = "outcome_unknown"
    elif at_bank and status in ("submitted", "awaiting_second_signer", "accepted") and bank_answer in ("not_found", "no_provider"):
      answer = bank_answer
    else:
      return not_resolvable
    await session.execute(
      text("UPDATE payment_orders SET status = 'cancelled', cancelled_at = now(), cancelled_by = :u, outcome_unknown_at = NULL WHERE id = :id"), ids
    )
    detail = {"resolution": "not_at_bank", "by": "person", "bank_answer": answer}
    if at_bank:
      detail["provider_payment_id"] = order["provider_payment_id"]
    await _record(session, ids, "cancelled", status, "cancelled", detail)
    return {"ok": True, "status": "cancelled"}

  if not (
    (status == "submitted" and (at_bank or unknown))
    or status in ("awaiting_second_signer", "accepted")
    or (status == "executed" and order["supplier_invoice_payment_id"] is None)
  ):
    return not_resolvable
  payment = (
    (
      await session.execute(
        text("""
          SELECT p.id, p.supplier_invoice_id, p.amount, p.transaction_id,
                 EXISTS (SELECT 1 FROM payment_orders po WHERE po.supplier_invoice_payment_id = p.id) AS taken
            FROM supplier_invoice_payments p WHERE p.id = CAST(CAST(:payment AS text) AS uuid) AND p.company_id = :c
        """),
        {"c": ids["c"], "payment": str(supplier_invoice_payment_id)},
      )
    )
    .mappings()
    .one_or_none()
  )
  if payment is None or payment["supplier_invoice_id"] != order["supplier_invoice_id"]:
    return _unresolved("payment_not_found", str(supplier_invoice_payment_id))
  if abs(payment["amount"] - order["amount"]) > Decimal("0.01") or payment["taken"]:
    return _unresolved("payment_mismatch", str(supplier_invoice_payment_id))
  await session.execute(
    text("""
      UPDATE payment_orders
         SET status = 'executed', executed_at = coalesce(executed_at, now()), outcome_unknown_at = NULL,
             supplier_invoice_payment_id = :payment, matched_transaction_id = :transaction, matched_at = now()
       WHERE id = :id
    """),
    {"id": ids["id"], "payment": payment["id"], "transaction": payment["transaction_id"]},
  )
  await _record(
    session,
    ids,
    "matched",
    status,
    "executed",
    {
      "supplier_invoice_payment_id": str(payment["id"]),
      "transaction_id": None if payment["transaction_id"] is None else str(payment["transaction_id"]),
      "by": "person",
      "resolution": "paid",
    },
  )
  return {"ok": True, "status": "executed"}


async def _record(session: AsyncSession, ids: dict[str, UUID], event_type: str, from_status: str, to_status: str, detail: dict[str, Any]) -> None:
  """The event of a resolution, in its transaction: one that cannot be written undoes the resolution (order_events' insert never
  raises)."""
  await session.execute(
    text("""
      INSERT INTO payment_order_events (company_id, payment_order_id, event_type, from_status, to_status, actor_user_id, detail)
      VALUES (:c, :id, :event, :from, :to, :u, CAST(:detail AS jsonb))
    """),
    {**ids, "event": event_type, "from": from_status, "to": to_status, "detail": json.dumps(detail)},
  )
