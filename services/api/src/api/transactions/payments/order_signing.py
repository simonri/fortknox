"""Signing approved payment orders with BankID (port of src/lib/payments/orders/signing.ts).

  start:   the month's cap on bank payments (allowance), the bank's signing capabilities and the company's verification are checked
           before anything changes -> the orders are claimed (approved -> submitted, one signing batch, one RPC) -> each payment is
           created at the bank ONCE: the write-ahead marker first, then the create, then its id stored at once -> a signing basket when
           there are several -> BankID starts and the person gets the challenge (autostart token or QR data).
  poll:    the signer's screen polls; pending returns fresh QR data, an abandoned, cancelled or expired BankID cancels the unsigned
           payments at the bank and sends the orders back to approved (to sign anew), a finalised one reads each payment's status.
  restart: reads where each payment stands at the bank, then signs what still waits through rebatch_payment_orders_for_signing, which
           re-checks every invoice under lock: the same signing when nothing dropped out, a new one over the same payments otherwise. A
           payment whose earlier BankID the bank let expire cannot be signed again at Open Payments (a second authorisation answers
           FORMAT_ERROR): it is cancelled at the bank, its order claimed again, and a new payment created under a new idempotency key
           (_recreate_after_expired_signing).
  second:  a bank that waits for another signatory and takes that signature through the API (order_second_signature) gets it as a new
           authorisation on the same basket or payment, under the other signatory's PSU-ID (start_second_signature); the poll follows it.
           Nothing is created or cancelled for it: the first signature stands whatever the second one does.

What may never happen, and how (the payment_orders migration, rules 1, 2, 5):
  - A second payment for one order. Payment APIs may have no idempotency (Open Payments creates a second payment for a repeated
    request): the claim comes first, the marker is written before every create, a create is never repeated, and a create whose outcome
    is unknown holds its order (outcome_unknown_at) instead of failing it, until the bank's debit or a person resolves it.
  - An order going back to approved, or final, while the bank still holds a payment for it. When a signing cannot go on, the payments
    already created are cancelled at the bank first, and only a confirmed cancel releases an order (order_release). An order whose cancel
    is not confirmed stays submitted with its payment id, for the status poll or a person.
  - BankID for an invoice that no longer needs paying: the claim and the restart re-check the invoices under lock, and BankID starts only
    after one more look.

Every step is committed before the next bank call (keep_written), as Accounted's writes were autocommitted: a marker, a payment id or a
release must outlast a request that dies while the bank answers, and no row lock is held while it does.
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from api.auth.bankid_signer import normalize_signer_personal_number, remember_signer_personal_number
from api.auth.resource_psu import remember_batch_psu
from api.bookkeeping.rows import pg_error_message
from api.common.dates import today_iso_stockholm
from api.common.invariants.uuid import is_uuid
from api.companies.trusted_origin import get_canonical_app_origin
from api.invoices.service import OperationOutcome
from api.transactions.bank_return_bounce import via_canonical_origin
from api.transactions.operation_context import OperationContext
from api.transactions.payments import initiation_provider
from api.transactions.payments.allowance import bank_payments_allowance_refusal
from api.transactions.payments.initiation_provider import (
  CreatedPayment,
  PayeeInstruction,
  PaymentCancelResult,
  PaymentInitiationProvider,
  PaymentInstruction,
  PaymentPartyContext,
  PaymentProviderError,
  ProviderWriteOutcome,
  SigningChallenge,
  SigningMethod,
  SigningRedirectReturn,
  provider_write_outcome,
)
from api.transactions.payments.order_apply_state import apply_provider_state
from api.transactions.payments.order_claim import claim_payment_orders_for_signing, payment_order_row, rebatch_payment_orders_for_signing
from api.transactions.payments.order_events import log_payment_order_events
from api.transactions.payments.order_lifecycle import bank_day_for
from api.transactions.payments.order_party import build_party_context
from api.transactions.payments.order_readiness import verification_required_for
from api.transactions.payments.order_release import (
  ReleaseActor,
  StoppedSigning,
  cancel_for_closed_invoice,
  end_failed_signing,
  keep_written,
  release_order,
  stop_signing_orders,
  unpayable_orders,
  write_quietly,
)
from api.transactions.payments.order_return_url import PAYMENT_SIGNING_RETURN_PATH, payment_signing_return_url
from api.transactions.payments.order_second_signature import second_signature_here, second_signature_via_api
from api.transactions.payments.order_skattekonto_day import day_taken_refusal, is_day_taken_error, skattekonto_day_refusal
from api.transactions.payments.order_status import is_bank_confirming
from api.transactions.payments.order_switched_on import open_payments_door
from api.transactions.payments.order_types import provider_product, sanitized_provider_message, signing_target_of
from api.transactions.payments.order_verification_record import record_verification_check

type Row = dict[str, Any]

FOLLOW_BANK_CONFIRMATION = timedelta(minutes=5)
"""How long after a finalised BankID the signing poll keeps reading a payment the bank still answers RCVD for. Handelsbanken confirmed one
payment of a basket of five a few minutes after the rest (crm desk #1267); past this the status sync (every 15 minutes) follows it."""

PERMANENT_SIGNING_FAILURES = frozenset(
  {
    "PSU_RIGHTS_MISSING",
    "PSU_CREDENTIALS_INVALID",
    "PSU_OPEN_BANKING_RIGHTS_MISSING",
    "BANK_AGREEMENT_MISSING",
    "PAYMENT_PRODUCT_AGREEMENT_MISSING",
    "BANKID_NOT_ACTIVATED",
    "BANKID_EXTENDED_USE_REQUIRED",
    "KYC_INVALID",
    "TPP_KYC_INVALID",
    "AMOUNT_LIMITATION_CONTROL_FAILED",
    "SCA_REDIRECT_UNSUPPORTED",
  }
)
"""Codes after which signing again cannot help: the person lacks the rights or an agreement at the bank, the bank refused for good, or the
way out is in the online bank (the provider's documented action). The web's payment-order-status.ts mirrors them."""

_CLAIM_CODES = {
  "not_found": "PAYMENT_ORDER_NOT_FOUND",
  "not_approved": "PAYMENT_ORDERS_WRONG_STATUS",
  "mixed_accounts": "PAYMENT_ORDERS_MIXED_ACCOUNTS",
  "mixed_currency": "PAYMENT_ORDERS_MIXED_CURRENCY",
  "ineligible": "PAYMENT_ORDERS_INELIGIBLE",
  "invalid_payload": "VALIDATION_ERROR",
}

_REBATCH_CODES = {
  "not_found": "PAYMENT_ORDER_NOT_FOUND",
  "not_active": "PAYMENT_SIGNING_NOT_ACTIVE",
  "create_in_progress": "PAYMENT_ORDER_CREATE_IN_PROGRESS",
  "nothing_to_sign": "PAYMENT_SIGNING_NOTHING_TO_SIGN",
  "ineligible": "PAYMENT_ORDERS_INELIGIBLE",
}


@dataclass(frozen=True, slots=True)
class _ReturnOrigin:
  """Where a signing on the bank's own page comes back: the app origin the request came to (the route resolves it to a trusted one), and
  the page when it is not Betalningar: the payment signing link's own (/betala/<token>)."""

  origin: str
  path: str | None = None


@dataclass(frozen=True, slots=True)
class _SigningPlan:
  method: SigningMethod
  redirect_only: bool


@dataclass(frozen=True, slots=True)
class _Loaded:
  batch: Row
  orders: list[Row]


def _refused(code: str, details: Mapping[str, Any] | None = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, details=None if details is None else dict(details))


def _ok(view: Mapping[str, Any]) -> OperationOutcome:
  return OperationOutcome(ok=True, data=dict(view))


_RETURN_ORIGIN_REQUIRED = _refused("VALIDATION_ERROR", {"field": "return_origin", "reason": "required_for_redirect"})


def _return_origin(input_: Mapping[str, Any]) -> _ReturnOrigin | None:
  origin = input_.get("returnOrigin")
  return _ReturnOrigin(origin, input_.get("returnPath")) if origin else None


# ── what a payment, an order and a signing are to this module ───────────────────────────────────────────────────


def _payee(order: Mapping[str, Any]) -> PayeeInstruction:
  name = order["payee_name"]
  match order["payee_type"]:
    case "bankgiro":
      return {"type": "bankgiro", "bankgiro": order["payee_bankgiro"] or "", "name": name}
    case "plusgiro":
      return {"type": "plusgiro", "plusgiro": order["payee_plusgiro"] or "", "name": name}
    case "bank_account":
      return {"type": "bank_account", "clearing": order["payee_clearing"] or "", "account": order["payee_account"] or "", "name": name}
    case _:
      return {"type": "iban", "iban": order["payee_iban"] or "", "bic": order["payee_bic"], "name": name}


def _instruction_for(order: Mapping[str, Any], attempt: int) -> PaymentInstruction:
  debtor = order["debtor_snapshot"]
  return {
    "endToEndId": order["end_to_end_id"],
    "attempt": attempt,
    "amount": order["amount"],
    "currency": order["currency"],
    "requestedExecutionDate": order["requested_execution_date"],
    "debtor": {"iban": debtor.get("iban"), "bban": debtor.get("bban"), "currency": debtor["currency"]},
    "payee": _payee(order),
    "reference": {"type": order["reference_type"], "value": order["reference"]},
  }


async def _create_attempts(ctx: OperationContext, orders: Sequence[Row]) -> dict[UUID, int]:
  """Which create of each order this is: one more than the payments the bank confirmed cancelled for it (every confirmed cancel is a
  provider_cancelled event naming the payment). The number goes into the create's idempotency key, so a replay of the first key never
  answers a cancelled payment. A read that fails raises: the claim then waits for the stale-claim sweep, which releases a claim whose
  create never started."""
  rows = await ctx.session.execute(
    text("""
      SELECT payment_order_id, count(*) AS cancelled FROM payment_order_events
       WHERE company_id = :c AND event_type = 'provider_cancelled' AND payment_order_id = ANY(CAST(:ids AS uuid[]))
       GROUP BY payment_order_id
    """),
    {"c": ctx.company_id, "ids": [o["id"] for o in orders]},
  )
  cancelled = {row.payment_order_id: row.cancelled for row in rows}
  return {o["id"]: cancelled.get(o["id"], 0) + 1 for o in orders}


def _error_code_of(error: BaseException) -> str:
  return error.code if isinstance(error, PaymentProviderError) else "UNEXPECTED_ERROR"


def _create_refusal_code(code: str, order: Mapping[str, Any]) -> str:
  """The code a refused create is reported with. A bankgiro under hard OCR control takes OCR references only; the bank answers
  OCR_REF_INVALID also when the payment carried a message instead (the invoice had no OCR), and then the fix is to add the OCR, not to
  correct one."""
  return "OCR_REF_REQUIRED" if code == "OCR_REF_INVALID" and order["reference_type"] != "ocr" else code


def _http_status_of(error: BaseException) -> int | None:
  return error.http_status if isinstance(error, PaymentProviderError) else None


def _read_failure(error: BaseException) -> str:
  """The answer for a call that read or asked the bank and failed: nothing was created by it."""
  if isinstance(error, PaymentProviderError) and (error.retryable or error.outcome_unknown):
    return "PAYMENT_PROVIDER_UNAVAILABLE"
  return "PAYMENT_PROVIDER_REFUSED"


def _create_failure(outcome: ProviderWriteOutcome) -> str:
  """The answer for a create that failed, by what the bank may hold."""
  if outcome == "unknown":
    return "PAYMENT_ORDERS_OUTCOME_UNKNOWN"
  return "PAYMENT_PROVIDER_UNAVAILABLE" if outcome == "not_sent" else "PAYMENT_PROVIDER_REFUSED"


def _is_waiting(order: Mapping[str, Any]) -> bool:
  """A payment waiting at the bank, unsigned, in its signing."""
  return order["status"] == "submitted" and bool(order["provider_payment_id"]) and not order["outcome_unknown_at"]


def _is_create_unfinished(order: Mapping[str, Any]) -> bool:
  """A claimed order whose create has not ended: on its way to the bank, or never started by a request that died."""
  return order["status"] == "submitted" and not order["provider_payment_id"] and not order["outcome_unknown_at"]


def _awaits_second_signer(order: Mapping[str, Any]) -> bool:
  """A payment the bank holds for another signatory, in its signing."""
  return order["status"] == "awaiting_second_signer" and bool(order["provider_payment_id"])


def _second_signature_open(batch: Mapping[str, Any]) -> bool:
  """A second signature started since the signing's last BankID finalised (start_second_signature): the batch's current authorisation is
  the other signatory's, and the poll follows it. The batch stays awaiting_second_signer throughout; a finalised poll sets signed_at, a
  failed one clears signing_started_at (no BankID runs any more)."""
  if batch["status"] != "awaiting_second_signer" or not batch["provider_authorisation_id"] or not batch["signing_started_at"]:
    return False
  return batch["signed_at"] is None or batch["signing_started_at"] > batch["signed_at"]


def _finished_signing_status(statuses: Sequence[str]) -> str:
  """The batch status a finalised BankID leaves, from where the signing's payments stand at the bank."""
  if "awaiting_second_signer" in statuses:
    return "awaiting_second_signer"
  return "rejected" if statuses and all(s == "rejected" for s in statuses) else "signed"


async def _load_batch(ctx: OperationContext, batch_id: UUID | str) -> _Loaded | None:
  if not is_uuid(str(batch_id)):
    return None
  scope = {"c": ctx.company_id, "batch": batch_id}
  batch = (await ctx.session.execute(text("SELECT * FROM payment_order_batches WHERE id = :batch AND company_id = :c"), scope)).mappings().one_or_none()
  if batch is None:
    return None
  orders = await ctx.session.execute(text("SELECT * FROM payment_orders WHERE company_id = :c AND batch_id = :batch ORDER BY created_at, id"), scope)
  return _Loaded(dict(batch), [payment_order_row(row) for row in orders.mappings()])


async def _reload_batch(ctx: OperationContext, batch_id: UUID) -> _Loaded | None:
  """_load_batch where a failed read is handled: the session stays usable."""
  async with ctx.session.begin_nested():
    return await _load_batch(ctx, batch_id)


def _view(
  batch: Mapping[str, Any],
  orders: Iterable[Mapping[str, Any]],
  challenge: SigningChallenge | None = None,
  failure: str | None = None,
  step: str | None = None,
  follow_up: bool = False,
) -> Row:
  """SigningView. `status`: the batch's, except that a second signature waiting for its BankID reads awaiting_signature while the batch
  stays awaiting_second_signer (_second_signature_view). `challenge`: only for the person signing: a QR or autostart token is theirs
  alone. `step`: which BankID step the bank is at when it signs in several. `follow_up`: the signing is over and the bank is still
  confirming a payment of it (bank_confirming): the poll reads those payments again, so ask again; False once the bank confirmed them,
  and after FOLLOW_BANK_CONFIRMATION. `second_signature_here`: the bank waits for another signatory and takes that signature through the
  API; False when the bank takes it in its online bank. `sign_anew`: the orders this answer let go after a BankID that ended unsigned, to
  be signed anew in a new signing; empty otherwise, and when the bank kept a payment (a person looks first)."""
  return {
    "batch_id": str(batch["id"]),
    "status": batch["status"],
    "challenge": challenge,
    "failure_code": failure,
    "step": step,
    "follow_up": follow_up,
    "second_signature_here": False,
    "sign_anew": [],
    "orders": [
      {
        "id": str(o["id"]),
        "status": o["status"],
        "provider_status": o["provider_status"],
        "outcome_unknown": bool(o["outcome_unknown_at"]),
        "bank_confirming": is_bank_confirming(o, batch["status"]),
      }
      for o in orders
    ],
  }


def _second_signature_view(batch: Mapping[str, Any], orders: Iterable[Mapping[str, Any]], challenge: SigningChallenge | None, step: str | None) -> Row:
  """A second signature in progress, as the screen follows it: a signing that waits for a BankID (the person's challenge, polled), though
  the batch stays awaiting_second_signer until it finalises (_second_signature_open)."""
  return {**_view(batch, orders, challenge, None, step), "status": "awaiting_signature"}


async def _with_second_signature(ctx: OperationContext, signing: Row) -> Row:
  """The view, with where the bank takes the second signature when it waits for one (order_second_signature)."""
  if signing["status"] != "awaiting_second_signer":
    return signing
  waiting = [o["id"] for o in signing["orders"] if o["status"] == "awaiting_second_signer"]
  try:
    async with ctx.session.begin_nested():
      via_api = await second_signature_via_api(ctx.session, ctx.company_id, waiting)
  except DBAPIError as e:
    # Without the bank's word the screen names the online bank, as it did before.
    ctx.log.warning("where the bank takes the second signature could not be read", batchId=signing["batch_id"], error=pg_error_message(e))
    return signing
  return {**signing, "second_signature_here": second_signature_here(waiting, via_api)}


def _confirming_at_bank(batch: Mapping[str, Any], orders: Iterable[Row]) -> list[Row]:
  """The signed payments of a finished signing the bank still answers RCVD for, while the poll follows them."""
  if batch["signed_at"] is None or datetime.now(UTC) - batch["signed_at"] >= FOLLOW_BANK_CONFIRMATION:
    return []
  return [o for o in orders if is_bank_confirming(o, batch["status"]) and o["provider_payment_id"]]


async def _plan_signing(
  provider: PaymentInitiationProvider, party: PaymentPartyContext, order_count: int, requested: SigningMethod
) -> _SigningPlan | OperationOutcome:
  """How this bank will sign, decided up front, before any payment exists: a bank that signs only on its own page signs by redirect
  whatever was asked (and the party says it prefers that page), a bank that signs only in our screen takes the decoupled method asked for
  (or QR when its page was asked for), a bank that does neither is refused, and so is a basket it does not take."""
  try:
    capabilities = await provider.get_bank_capabilities(party)
  except Exception as e:
    return _refused(_read_failure(e), {"provider_code": _error_code_of(e)})
  if not capabilities["decoupled"] and not capabilities["redirect"]:
    return _refused("PAYMENT_SIGNING_REDIRECT_UNSUPPORTED")
  basket = capabilities["basket"]
  if order_count > 1 and not basket["supported"]:
    return _refused("PAYMENT_SIGNING_BASKET_UNSUPPORTED", {"max": 1})
  most = basket["maxPayments"]
  if order_count > 1 and most is not None and order_count > most:
    return _refused("PAYMENT_SIGNING_BASKET_TOO_LARGE", {"max": most})
  if not capabilities["decoupled"]:
    return _SigningPlan("redirect", redirect_only=True)
  return _SigningPlan("qr" if requested == "redirect" and not capabilities["redirect"] else requested, redirect_only=False)


def _plan_party(party: PaymentPartyContext, plan: _SigningPlan) -> PaymentPartyContext:
  """The plan applied to the party: a bank that signs only on its own page is asked for that page from the first call."""
  return {**party, "redirectPreferred": True} if plan.redirect_only else party


async def _read_and_apply(ctx: OperationContext, provider: PaymentInitiationProvider, party: PaymentPartyContext, order: Row) -> str:
  """Where the bank holds the order's payment now, applied to the order: the status it has afterwards."""
  state = await provider.get_payment_state(party, order["provider_payment_id"], provider_product(order))
  status = await apply_provider_state(ctx.session, order, state, ctx.user_id, ctx.log)
  await keep_written(ctx.session)
  return status


# ── one create at the bank: the marker, the call, the answer ────────────────────────────────────────────────────

_CLAIMED = "WHERE id = :id AND company_id = :c AND batch_id = :batch AND status = 'submitted' AND provider_payment_id IS NULL"


def _claimed(ctx: OperationContext, batch_id: UUID, order: Mapping[str, Any], **values: Any) -> Row:
  return {"id": order["id"], "c": ctx.company_id, "batch": batch_id, **values}


def _event(ctx: OperationContext, event_type: str, *, batch: UUID | None = None, order: UUID | None = None, **columns: Any) -> Row:
  return {"company_id": ctx.company_id, "payment_order_id": order, "batch_id": batch, "event_type": event_type, "actor_user_id": ctx.user_id, **columns}


def _actor(ctx: OperationContext) -> ReleaseActor:
  return ReleaseActor(ctx.user_id, ctx.log)


async def _begin_create(ctx: OperationContext, batch_id: UUID, order: Row) -> bool:
  """The write-ahead marker, before the bank is asked: a create that dies midway is never mistaken for one that was never sent. False
  when the order moved since the claim; nothing is then sent for it."""
  marked = await write_quietly(
    ctx.session,
    f"UPDATE payment_orders SET create_started_at = clock_timestamp() {_CLAIMED} AND outcome_unknown_at IS NULL AND create_started_at IS NULL",
    _claimed(ctx, batch_id, order),
  )
  await keep_written(ctx.session)
  return marked == 1


async def _store_provider_payment(ctx: OperationContext, batch_id: UUID, order: Row, created: CreatedPayment) -> bool:
  """Store the bank's id the moment it exists, ending the create. Tried twice, and an earlier attempt whose answer was lost counts: the
  order already holds this id. The bank's own id answers an outcome nobody knew."""
  payment_id = created["providerPaymentId"]
  for _ in range(2):
    stored = await write_quietly(
      ctx.session,
      f"""
        UPDATE payment_orders SET provider_payment_id = :payment, provider_payment_product = :product, provider_status = :status,
               provider_status_at = clock_timestamp(), create_started_at = NULL, outcome_unknown_at = NULL {_CLAIMED}
      """,
      _claimed(ctx, batch_id, order, payment=payment_id, product=created["product"], status=created["providerStatus"]),
    )
    if stored == 1:
      await keep_written(ctx.session)
      return True
    try:
      async with ctx.session.begin_nested():
        held = await ctx.session.scalar(
          text("SELECT provider_payment_id FROM payment_orders WHERE id = :id AND company_id = :c"), {"id": order["id"], "c": ctx.company_id}
        )
    except DBAPIError:
      continue
    if held == payment_id:
      return True
  return False


async def _fail_order(ctx: OperationContext, batch_id: UUID, order: Row, code: str, message: str | None) -> None:
  """The bank refused the instruction itself: nothing exists there, and the same instruction would be refused again."""
  failed = await write_quietly(
    ctx.session,
    f"""
      UPDATE payment_orders SET status = 'failed', create_started_at = NULL, provider_error_code = :code, provider_error_message = :message,
             provider_status_at = clock_timestamp() {_CLAIMED}
    """,
    _claimed(ctx, batch_id, order, code=code, message=message),
  )
  if failed == 1:
    event = _event(ctx, "error", batch=batch_id, order=order["id"], from_status="submitted", to_status="failed", detail={"code": code})
    await log_payment_order_events(ctx.session, [event], ctx.log)
  else:
    ctx.log.error("bank refused a payment but its order could not be failed", orderId=str(order["id"]), batchId=str(batch_id), code=code)
  await keep_written(ctx.session)


async def _hold_outcome_unknown(ctx: OperationContext, batch_id: UUID, order: Row, code: str) -> None:
  """The create may have reached the bank and no id is held: the order stays in payment until resolved."""
  held = await write_quietly(
    ctx.session,
    f"""
      UPDATE payment_orders SET outcome_unknown_at = clock_timestamp(), create_started_at = NULL, provider_error_code = :code
      {_CLAIMED} AND outcome_unknown_at IS NULL
    """,
    _claimed(ctx, batch_id, order, code=code),
  )
  if held == 1:
    event = _event(ctx, "outcome_unknown", batch=batch_id, order=order["id"], detail={"code": code, "source": "signing"})
    await log_payment_order_events(ctx.session, [event], ctx.log)
  else:
    # The marker stays; the stale-claim sweep marks the outcome unknown later.
    ctx.log.error("payment create outcome unknown and its order could not be held", orderId=str(order["id"]), batchId=str(batch_id), code=code)
  await keep_written(ctx.session)


async def _cancel_orphan(
  ctx: OperationContext, provider: PaymentInitiationProvider, party: PaymentPartyContext, batch_id: UUID, order: Row, created: CreatedPayment
) -> bool:
  """A payment the bank created whose id no order holds: cancel it there. True only for a confirmed cancel, recorded on the order it was
  created for."""
  payment_id = created["providerPaymentId"]
  answer: PaymentCancelResult | None = None
  try:
    answer = await provider.cancel_payment(party, payment_id, created["product"])
  except Exception:
    pass  # reported below
  outcome = answer["outcome"] if answer else "no_answer"
  ids = {"orderId": str(order["id"]), "providerPaymentId": payment_id}
  if answer and outcome == "cancelled":
    ctx.log.warning("orphan bank payment cancelled", **ids)
    detail = {"provider_payment_id": payment_id, "orphan": True}
    event = _event(ctx, "provider_cancelled", batch=batch_id, order=order["id"], provider_status=answer["providerStatus"], detail=detail)
  else:
    ctx.log.error("orphan bank payment could not be cancelled", **ids, answer=outcome)
    detail = {"code": "ORPHAN_CANCEL_NOT_CONFIRMED", "provider_payment_id": payment_id, "answer": outcome}
    event = _event(ctx, "error", batch=batch_id, order=order["id"], detail=detail)
  await log_payment_order_events(ctx.session, [event], ctx.log)
  await keep_written(ctx.session)
  return outcome == "cancelled"


async def _stop_signing(
  ctx: OperationContext, provider: PaymentInitiationProvider, party: PaymentPartyContext, batch_id: UUID, reason: str, handled: Collection[UUID] = frozenset()
) -> StoppedSigning:
  """A signing that cannot go on: its orders, read where they stand now, end where the bank leaves them, and the batch ends as failed
  (stop_signing_orders)."""
  orders: list[Row] = []
  try:
    loaded = await _reload_batch(ctx, batch_id)
    orders = loaded.orders if loaded else []
  except DBAPIError as e:
    ctx.log.exception("stopped signing could not read its orders", error=pg_error_message(e), batchId=str(batch_id), reason=reason)
  stopped = await stop_signing_orders(ctx.session, _actor(ctx), ctx.company_id, provider, party, batch_id, orders, reason, handled)
  await keep_written(ctx.session)
  return stopped


# ── BankID ──────────────────────────────────────────────────────────────────────────────────────────────────────


def _signing_redirect(method: SigningMethod, ret: _ReturnOrigin | None, batch_id: UUID) -> SigningRedirectReturn | None:
  """The bank's own page needs a way back: Betalningar on the app origin (or the signing link's page), the batch named, the batch id as
  the state the bank echoes. None for a signing in our screen. Connect takes returns on the canonical origin only: a brand host's return
  goes through the hop there."""
  if method != "redirect" or ret is None:
    return None
  target = payment_signing_return_url(ret.origin, str(batch_id), PAYMENT_SIGNING_RETURN_PATH if ret.path is None else ret.path)
  return {"returnUrl": via_canonical_origin(target, get_canonical_app_origin()), "returnState": str(batch_id)}


async def _claim_authorisation(ctx: OperationContext, batch: Mapping[str, Any], started: Mapping[str, Any], status: str) -> Row | None:
  """The BankID just started becomes the signing's current one, only while the signing stands as `batch` was read. None when it moved, or
  when the write failed."""
  try:
    async with ctx.session.begin_nested():
      updated = await ctx.session.execute(
        text("""
          UPDATE payment_order_batches
             SET status = :status, provider_authorisation_id = :authorisation, signing_method = :method, signer_user_id = :u,
                 signing_started_at = clock_timestamp()
           WHERE id = :id AND company_id = :c AND status = :read_status AND provider_authorisation_id IS NOT DISTINCT FROM CAST(:read_authorisation AS text)
          RETURNING *
        """),
        {
          "id": batch["id"],
          "c": ctx.company_id,
          "u": ctx.user_id,
          "status": status,
          "authorisation": started["providerAuthorisationId"],
          "method": started["method"],
          "read_status": batch["status"],
          "read_authorisation": batch["provider_authorisation_id"],
        },
      )
      row = updated.mappings().one_or_none()
  except DBAPIError:
    return None
  await keep_written(ctx.session)
  return dict(row) if row else None


async def _begin_sca(
  ctx: OperationContext,
  provider: PaymentInitiationProvider,
  party: PaymentPartyContext,
  batch: Row,
  method: SigningMethod,
  ret: _ReturnOrigin | None,
) -> OperationOutcome:
  if method == "redirect" and ret is None:
    return _RETURN_ORIGIN_REQUIRED
  session, batch_id = ctx.session, batch["id"]
  # Every order of this signing must still be waiting at the bank in it: a late answer must never start BankID over an order that moved
  # on.
  loaded = await _load_batch(ctx, batch_id)
  orders = loaded.orders if loaded else []
  waiting = [o for o in orders if _is_waiting(o)]
  if len(waiting) != batch["order_count"] or len(waiting) != len(orders):
    return _refused("PAYMENT_SIGNING_NOT_ACTIVE")
  current = loaded.batch if loaded else batch
  target = signing_target_of(current, waiting)
  if target is None:
    return _refused("PAYMENT_SIGNING_NOT_ACTIVE")
  # One more look right before BankID: an invoice paid another way since the claim leaves its payment waiting, unsigned, for the status
  # sync to cancel.
  unpayable = await unpayable_orders(session, waiting)
  if unpayable:
    return _refused("PAYMENT_ORDERS_INELIGIBLE", {"orders": [str(o["id"]) for o in waiting if o["id"] in unpayable]})

  await keep_written(session)
  try:
    started = await provider.start_signing(party, target, method, _signing_redirect(method, ret, batch_id))
  except Exception as e:
    code = _error_code_of(e)
    ctx.log.warning("payment signing did not start", batchId=str(batch_id), code=code)
    if isinstance(e, PaymentProviderError) and e.outcome_unknown:
      # A BankID request may already be on the person's phone: nothing is undone, and the status poll reads what the bank decides.
      return _refused("PAYMENT_PROVIDER_UNAVAILABLE", {"provider_code": code, "outcome_unknown": True})
    permanent = code in PERMANENT_SIGNING_FAILURES
    if permanent:
      # Signing again cannot help: the payments are cancelled at the bank and the orders go back to approved, to be paid another way or
      # by another signer.
      await _stop_signing(ctx, provider, party, batch_id, code)
    # signing_start_refused: the bank refused to start, nothing else moved (restart reads it to decide on a recreate).
    start_refused = not permanent and not (isinstance(e, PaymentProviderError) and e.retryable)
    return _refused(_start_failure(e), {"provider_code": code, "http_status": _http_status_of(e), "signing_start_refused": start_refused})

  updated = await _claim_authorisation(ctx, current, started, "awaiting_signature")
  if updated is None:
    return _refused("PAYMENT_ORDERS_WRONG_STATUS")
  moved: int | None = None
  move_error: DBAPIError | None = None
  try:
    async with session.begin_nested():
      result = await session.execute(
        text("UPDATE payment_orders SET status = 'awaiting_signature' WHERE company_id = :c AND batch_id = :batch AND status = 'submitted' RETURNING id"),
        {"c": ctx.company_id, "batch": batch_id},
      )
      moved = len(result.all())
  except DBAPIError as e:
    move_error = e
  if moved != len(waiting):
    # An order left 'submitted' while the bank started BankID (an unsigned payment released here, a bank status applied), or nobody knows
    # whether one did: a signature could pay a payment whose order moved on. The challenge is never handed out, and the signing ends
    # before its payments are cancelled, so no poll offers it meanwhile (end_failed_signing).
    code = "ORDER_MOVED_DURING_SIGNING_START"
    ctx.log.warning(
      "an order of the signing moved while BankID started", batchId=str(batch_id), moved=moved, expected=len(waiting), error=move_error is not None
    )
    # The orders as they stand now, or, when they cannot be read, the ones that waited before the bank call: cancel_and_release reads each
    # order again before it asks the bank, so a stale row stops nothing that moved on.
    to_stop: Sequence[Row] = waiting
    try:
      reloaded = await _reload_batch(ctx, batch_id)
      to_stop = reloaded.orders if reloaded else waiting
    except DBAPIError as e:
      ctx.log.exception("ended signing could not read its orders", error=pg_error_message(e), batchId=str(batch_id))
    await end_failed_signing(
      session,
      _actor(ctx),
      ctx.company_id,
      provider,
      party,
      {"batchId": batch_id, "authorisationId": started["providerAuthorisationId"]},
      to_stop,
      {"reason": code, "detail": {"code": code, "stage": "start"}},
    )
    await keep_written(session)
    if move_error is not None:
      raise move_error
    return _refused("PAYMENT_SIGNING_NOT_ACTIVE")
  await log_payment_order_events(session, [_event(ctx, "signing_started", batch=batch_id, detail={"method": started["method"]})], ctx.log)
  await keep_written(session)
  refreshed = await _load_batch(ctx, batch_id)
  return _ok(_view(updated, refreshed.orders if refreshed else waiting, started["challenge"], None, started.get("step")))


def _start_failure(error: BaseException) -> str:
  return "PAYMENT_SIGNING_REDIRECT_UNSUPPORTED" if _error_code_of(error) == "SCA_REDIRECT_UNSUPPORTED" else _read_failure(error)


async def _create_basket(
  ctx: OperationContext, provider: PaymentInitiationProvider, party: PaymentPartyContext, batch: Row, orders: Sequence[Row]
) -> Row | OperationOutcome:
  """A basket over the payments of a signing, stored once: the batch with it, or the refusal."""
  await keep_written(ctx.session)
  try:
    basket = await provider.create_signing_basket(party, [o["provider_payment_id"] for o in orders], str(batch["id"]))
  except Exception as e:
    # A basket nobody signs is harmless; the payments in it are cancelled.
    await _stop_signing(ctx, provider, party, batch["id"], f"BASKET_{_error_code_of(e)}")
    return _refused(_read_failure(e), {"provider_code": _error_code_of(e)})
  basket_id = basket["providerBasketId"]
  stored = await write_quietly(
    ctx.session,
    "UPDATE payment_order_batches SET provider_batch_id = :basket WHERE id = :id AND company_id = :c AND status = 'created' AND provider_batch_id IS NULL",
    {"id": batch["id"], "c": ctx.company_id, "basket": basket_id},
  )
  if stored != 1:
    ctx.log.error("signing basket created at the bank but not stored", batchId=str(batch["id"]), providerBasketId=basket_id)
    await _stop_signing(ctx, provider, party, batch["id"], "BASKET_NOT_STORED")
    return _refused("PAYMENT_PROVIDER_UNAVAILABLE")
  await keep_written(ctx.session)
  return {**batch, "provider_batch_id": basket_id}


async def _reattest_with_bank_day(ctx: OperationContext, orders: Sequence[Row], today: str) -> OperationOutcome | None:
  """An approved order whose day the bank cannot pay on (prepared before a weekend, or long ago) is re-attested by the signer with the
  next banking day: back to draft, the date, approved again, each step on the record. The instruction is immutable past draft, so this is
  the one honest way to move it; the person signing is the one attesting. The refusal, or None when every order may go on."""
  session = ctx.session
  moves = [(o, to) for o in orders if (to := bank_day_for(o["requested_execution_date"], today)) and to != o["requested_execution_date"]]
  # A skattekonto order whose new day already has an open skattekonto order stays approved and untouched: refused before the re-attest
  # (crm#1485).
  if day_taken := await skattekonto_day_refusal(session, ctx.company_id, moves):
    return day_taken
  for order, to in moves:
    from_ = order["requested_execution_date"]
    one = {"c": ctx.company_id, "id": order["id"]}
    back = await session.execute(
      text("""
        UPDATE payment_orders SET status = 'draft', approved_by = NULL, approved_at = NULL
         WHERE company_id = :c AND id = :id AND status = 'approved' RETURNING id
      """),
      one,
    )
    if len(back.all()) != 1:
      return _refused("PAYMENT_ORDERS_WRONG_STATUS", {"payment_order_id": str(order["id"])})
    unapproved = _event(ctx, "unapproved", order=order["id"], from_status="approved", to_status="draft")
    try:
      async with session.begin_nested():
        await session.execute(
          text("UPDATE payment_orders SET requested_execution_date = CAST(CAST(:day AS text) AS date) WHERE company_id = :c AND id = :id AND status = 'draft'"),
          {**one, "day": to},
        )
    except DBAPIError as e:
      if order["purpose"] != "skattekonto" or not is_day_taken_error(e):
        raise
      # Another order took the day after the check above: this one stays a draft on its old date, to be approved again, and the trail says
      # why.
      await log_payment_order_events(session, [{**unapproved, "detail": {"reason": "date_taken", "from": from_, "to": to}}], ctx.log)
      return day_taken_refusal(order["id"], to, None)
    again = await session.execute(
      text("""
        UPDATE payment_orders SET status = 'approved', approved_by = :u, approved_at = clock_timestamp()
         WHERE company_id = :c AND id = :id AND status = 'draft' RETURNING id
      """),
      {**one, "u": ctx.user_id},
    )
    approved = len(again.all()) == 1
    trail = [{**unapproved, "detail": {"reason": "date_moved", "from": from_, "to": to}}]
    if approved:
      detail = {"date_moved_from": from_, "date_moved_to": to}
      trail.append(_event(ctx, "approved", order=order["id"], from_status="draft", to_status="approved", detail=detail))
    await log_payment_order_events(session, trail, ctx.log)
    if not approved:
      return _refused("PAYMENT_ORDERS_WRONG_STATUS", {"payment_order_id": str(order["id"]), "date_moved_to": to})
    order["requested_execution_date"] = to
  await keep_written(session)
  return None


async def _send_and_sign(
  ctx: OperationContext,
  provider: PaymentInitiationProvider,
  party: PaymentPartyContext,
  batch: Row,
  orders: list[Row],
  method: SigningMethod,
  ret: _ReturnOrigin | None,
) -> OperationOutcome:
  """Every payment of a claimed signing created at the bank once (the marker, the create, the id stored), a basket over them when there
  are several, and BankID started. Shared by the first signing and a recreate after an expired one."""
  session, batch_id = ctx.session, batch["id"]
  attempts = await _create_attempts(ctx, orders)
  psu_kept = False
  for order in orders:
    order_id = order["id"]
    if not await _begin_create(ctx, batch_id, order):
      # The order moved since the claim (the stale-claim sweep let it go): nothing is sent for it, and the payments already created are
      # cancelled.
      ctx.log.warning("payment order moved before its create", orderId=str(order_id), batchId=str(batch_id))
      await _stop_signing(ctx, provider, party, batch_id, "ORDER_MOVED")
      return _refused("PAYMENT_SIGNING_NOT_ACTIVE", {"payment_order_id": str(order_id)})
    unsent = {"company_id": ctx.company_id, "order_id": order_id, "batch_id": batch_id, "provider_payment_id": None, "provider_status": None}
    try:
      created = await provider.create_payment(party, _instruction_for(order, attempts[order_id]))
    except Exception as e:
      outcome = provider_write_outcome(e)
      code = _create_refusal_code(_error_code_of(e), order) if outcome == "refused" else _error_code_of(e)
      ctx.log.warning("payment creation at the bank failed", orderId=str(order_id), code=code, outcome=outcome)
      if outcome == "unknown":
        await _hold_outcome_unknown(ctx, batch_id, order, code)
      elif outcome == "refused":
        await _fail_order(ctx, batch_id, order, code, sanitized_provider_message(e))
      else:
        await release_order(session, _actor(ctx), **unsent, reason="CREATE_NOT_SENT", error_code=code)
        await keep_written(session)
      await _stop_signing(ctx, provider, party, batch_id, "SIGNING_STOPPED", {order_id})
      return _refused(_create_failure(outcome), {"provider_code": code, "payment_order_id": str(order_id)})
    if not await _store_provider_payment(ctx, batch_id, order, created):
      not_stored = "PROVIDER_ID_NOT_STORED"
      ctx.log.error(
        "bank payment created but its id could not be stored",
        orderId=str(order_id),
        batchId=str(batch_id),
        providerPaymentId=created["providerPaymentId"],
      )
      released = None
      if await _cancel_orphan(ctx, provider, party, batch_id, order, created):
        released = await release_order(session, _actor(ctx), **unsent, reason=not_stored, error_code=not_stored)
        await keep_written(session)
      let_go = released in ("approved", "cancelled")
      if not let_go:
        await _hold_outcome_unknown(ctx, batch_id, order, not_stored)
      await _stop_signing(ctx, provider, party, batch_id, "SIGNING_STOPPED", {order_id})
      return _refused("PAYMENT_PROVIDER_UNAVAILABLE" if let_go else "PAYMENT_ORDERS_OUTCOME_UNKNOWN", {"payment_order_id": str(order_id)})
    order["provider_payment_id"] = created["providerPaymentId"]
    order["provider_payment_product"] = created["product"]
    order["provider_status"] = created["providerStatus"]
    # The bank holds a payment created with this PSU-ID: its status reads, a restart and a cancel send the same one (once per signing), and
    # the unattended reads the IP address the signing was started from.
    if not psu_kept:
      await _remember_psu(ctx, batch_id, party)
      psu_kept = True

  if batch["signing_target"] == "basket":
    with_basket = await _create_basket(ctx, provider, party, batch, orders)
    if isinstance(with_basket, OperationOutcome):
      return with_basket
    batch = with_basket
  return await _begin_sca(ctx, provider, party, batch, method, ret)


async def _remember_psu(ctx: OperationContext, batch_id: UUID, party: PaymentPartyContext) -> None:
  await remember_batch_psu(
    ctx.session, batch_id=batch_id, company_id=ctx.company_id, personal_number=party["signerPersonalNumber"], ip_address=party["psuIpAddress"]
  )


async def start_payment_signing(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """startPaymentSigning over `{orderIds, method, signer, returnOrigin, returnPath, today}`: the signing's view (_view)."""
  session = ctx.session
  ids = list(dict.fromkeys(str(id_) for id_ in input_["orderIds"]))
  if not ids:
    return _refused("PAYMENT_ORDERS_EMPTY_SELECTION")
  door = await open_payments_door(ctx)
  if not door["ok"]:
    return _refused("PAYMENTS_UNAVAILABLE", {"reason": door["reason"]})
  provider: PaymentInitiationProvider = door["provider"]

  rows = await session.execute(
    text("SELECT * FROM payment_orders WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[])) ORDER BY created_at, id"), {"c": ctx.company_id, "ids": ids}
  )
  preview = [payment_order_row(row) for row in rows.mappings()]
  if len(preview) != len(ids):
    return _refused("PAYMENT_ORDER_NOT_FOUND")
  if any(o["status"] != "approved" for o in preview):
    return _refused("PAYMENT_ORDERS_WRONG_STATUS")
  if len({o["cash_account_id"] for o in preview}) > 1:
    return _refused("PAYMENT_ORDERS_MIXED_ACCOUNTS")
  if len({o["currency"] for o in preview}) > 1:
    return _refused("PAYMENT_ORDERS_MIXED_CURRENCY")
  # The month's cap on bank payments, before anything moves or reaches the bank (allowance). Read outside the claim: two signings started
  # at the same moment can pass it by a few payments, accepted.
  if over_cap := await bank_payments_allowance_refusal(session, ctx.company_id, ids):
    return over_cap
  if refused := await _reattest_with_bank_day(ctx, preview, input_.get("today") or today_iso_stockholm()):
    return refused

  built = await build_party_context(ctx, preview[0], input_["signer"], require_signer=True)
  if not built["ok"]:
    return built["outcome"]

  # Before anything is claimed: how this bank signs (or that it cannot), and a company the provider has not verified (every payment would
  # be refused, TPP_KYC_INVALID). The verification is the company's, so it is asked for in the corporate context only; whether a
  # private-context payment (an enskild firma on the owner's agreement) needs one is the provider's open question, and until it is
  # answered such a payment is tried, and the bank's own TPP_KYC_INVALID is shown if it comes.
  plan = await _plan_signing(provider, built["ctx"], len(ids), input_["method"])
  if isinstance(plan, OperationOutcome):
    return plan
  ret = _return_origin(input_)
  if plan.method == "redirect" and ret is None:
    return _RETURN_ORIGIN_REQUIRED
  party = _plan_party(built["ctx"], plan)
  if verification_required_for(party["accountContext"]):
    try:
      verification = await provider.get_company_verification(party)
    except Exception as e:
      return _refused(_read_failure(e), {"provider_code": _error_code_of(e)})
    # Every provider answer is stored (order_verification_record), so the worklist and the pages know a company that verified once and
    # pays. Best-effort: a failed write never stands in the way of a signing.
    try:
      await record_verification_check(
        session, ctx.company_id, status=verification["status"], valid_until=verification["validUntil"], checked_at=datetime.now(UTC)
      )
    except Exception as e:
      ctx.log.warning("payments verification not stored at signing", err=pg_error_message(e) if isinstance(e, DBAPIError) else str(e))
    if verification["status"] != "valid":
      return _refused("PAYMENT_COMPANY_VERIFICATION_REQUIRED")

  claimed = await claim_payment_orders_for_signing(session, ctx.company_id, ids, provider.id, ctx.user_id)
  if not claimed["ok"]:
    return _refused(_CLAIM_CODES.get(claimed["code"], "PAYMENT_ORDERS_WRONG_STATUS"), {"claim_code": claimed["code"], "claim_details": claimed["details"]})
  await keep_written(session)

  started = await _send_and_sign(ctx, provider, party, claimed["batch"], claimed["orders"], plan.method, ret)
  if not started.ok:
    return await _with_signing_as_it_stands(ctx, claimed["batch"]["id"], started)
  await _remember_typed_signer(ctx, input_["signer"])
  return started


async def _with_signing_as_it_stands(ctx: OperationContext, batch_id: UUID, refusal: OperationOutcome) -> OperationOutcome:
  """A start refused after its claim moved the payments. An order that did not go back to approved (held with an unknown outcome, refused
  by the bank, or waiting unsigned at the bank) stays in this signing, and the same start can only be refused for it again, as changed in
  the meantime (crm#1357). The refusal then carries the signing as it stands (details.signing), so the screen signs it again or says where
  it stopped instead of offering the same start. A released order leaves the signing: with none left in it, the refusal stays as it was,
  and the same start may be tried again."""
  try:
    loaded = await _reload_batch(ctx, batch_id)
  except DBAPIError as e:
    ctx.log.warning("refused signing could not be read back", batchId=str(batch_id), error=pg_error_message(e))
    return refusal
  if loaded is None or not loaded.orders:
    return refusal
  details = refusal.details or {}
  return replace(refusal, details={**details, "signing": _view(loaded.batch, loaded.orders, None, details.get("provider_code"))})


async def _remember_typed_signer(ctx: OperationContext, signer: Mapping[str, Any]) -> None:
  """A number the person typed is remembered once the bank accepted a signing start with it, so the next payment asks for nothing. Best
  effort: a failed write costs one more typing, never the signing. Never on the payment signing link (lookupOnFile False): the number is
  the firmatecknare's, and the context's user is the sender."""
  if signer.get("lookupOnFile") is False:
    return
  typed = normalize_signer_personal_number(signer["personalNumber"])
  if not typed:
    return
  try:
    async with ctx.session.begin_nested():
      await remember_signer_personal_number(ctx.session, ctx.user_id, typed)
  except Exception as e:
    # The database's message only: SQLAlchemy's text carries the statement's parameters.
    ctx.log.warning("could not remember the signer", error=pg_error_message(e) if isinstance(e, DBAPIError) else type(e).__name__)


async def restart_payment_signing(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """restartPaymentSigning over `{batchId, method, signer, returnOrigin, returnPath}`: start BankID again. Each payment still waiting is
  read at the bank first: one the bank reports cancelled lets its order go (a status read showing the cancel confirms it), one the bank
  moved on (signed, executed, refused) moves its order on, and one whose invoice no longer needs paying is cancelled at the bank; a status
  that cannot be read stops the restart. What still waits is signed through rebatch_payment_orders_for_signing, which re-checks every
  invoice under lock: the same signing when nothing dropped out, otherwise a new one over the same payments, never new ones."""
  session = ctx.session
  provider = await initiation_provider.get_payment_initiation_provider(ctx.company_id)
  if provider is None:
    return _refused("PAYMENTS_UNAVAILABLE")
  loaded = await _load_batch(ctx, input_["batchId"])
  if loaded is None:
    return _refused("PAYMENT_ORDER_NOT_FOUND")
  batch, batch_id = loaded.batch, loaded.batch["id"]
  if batch["status"] not in ("created", "failed"):
    return _refused("PAYMENT_SIGNING_NOT_ACTIVE")
  # A create of this signing has not ended: nothing is signed until it has.
  if any(_is_create_unfinished(o) for o in loaded.orders):
    return _refused("PAYMENT_ORDER_CREATE_IN_PROGRESS")
  waiting = [o for o in loaded.orders if _is_waiting(o)]
  if not waiting:
    return _refused("PAYMENT_SIGNING_NOTHING_TO_SIGN")
  # The month's cap, before the bank is asked anything. The payments of this signing are counted once (they reached the bank this month
  # already), so signing what waits at the bank is refused only when the month is already past the cap (an allowance lowered, or two
  # signings that raced). Payments created in an earlier month count as this month's.
  if over_cap := await bank_payments_allowance_refusal(session, ctx.company_id, [o["id"] for o in waiting]):
    return over_cap

  # The payments exist at the bank: the PSU-ID they were created with leads.
  built = await build_party_context(ctx, waiting[0], input_["signer"], require_signer=True, batch_id=batch_id)
  if not built["ok"]:
    return built["outcome"]
  # The plan first: the bank's own page needs the origin to come back to before anything is read or moved.
  plan = await _plan_signing(provider, built["ctx"], len(waiting), input_["method"])
  if isinstance(plan, OperationOutcome):
    return plan
  ret = _return_origin(input_)
  if plan.method == "redirect" and ret is None:
    return _RETURN_ORIGIN_REQUIRED
  party = _plan_party(built["ctx"], plan)

  unpayable = await unpayable_orders(session, waiting)
  for order in waiting:
    try:
      state = await provider.get_payment_state(party, order["provider_payment_id"], provider_product(order))
    except Exception as e:
      # Not knowing where a payment stands holds the whole signing.
      return _refused(_read_failure(e), {"provider_code": _error_code_of(e), "payment_order_id": str(order["id"])})
    if state["status"] == "cancelled":
      await release_order(
        session,
        _actor(ctx),
        company_id=ctx.company_id,
        order_id=order["id"],
        batch_id=batch_id,
        provider_payment_id=order["provider_payment_id"],
        provider_status=state["providerStatus"],
        reason="BANK_REPORTS_CANCELLED",
      )
    elif state["status"] not in ("submitted", "awaiting_signature"):
      await apply_provider_state(session, order, state, ctx.user_id, ctx.log)
    elif order["id"] in unpayable:
      await cancel_for_closed_invoice(session, _actor(ctx), provider, party, order)
    await keep_written(session)

  reloaded = await _load_batch(ctx, batch_id)
  still = [o for o in (reloaded.orders if reloaded else []) if _is_waiting(o)]
  if not still:
    return _refused("PAYMENT_SIGNING_NOTHING_TO_SIGN")
  if len(still) != len(waiting):
    # Fewer payments than planned for: the basket rules are checked again for what is left.
    plan = await _plan_signing(provider, party, len(still), input_["method"])
    if isinstance(plan, OperationOutcome):
      return plan
  moved = await rebatch_payment_orders_for_signing(session, ctx.company_id, batch_id, ctx.user_id)
  if not moved["ok"]:
    return _refused(_REBATCH_CODES.get(moved["code"], "PAYMENT_SIGNING_NOT_ACTIVE"), {"rebatch_code": moved["code"], "rebatch_details": moved["details"]})
  next_ = moved["batch"]
  # The payments keep the PSU-ID they were created with, and the signing the IP address of the person restarting it, a new signing or the
  # same one: a signing started before the address was kept has none, and the status sync's reads at SEB and Länsförsäkringar are refused
  # without one.
  if built["storedPsu"]:
    await _remember_psu(ctx, next_["id"], party)
  if not moved["same"] and next_["signing_target"] == "basket":
    with_basket = await _create_basket(ctx, provider, party, next_, moved["orders"])
    if isinstance(with_basket, OperationOutcome):
      return with_basket
    next_ = with_basket
  started = await _begin_sca(ctx, provider, party, next_, plan.method, ret)
  # The payments had an authorisation before (this signing started once) and the bank refuses to start another on them: they are
  # recreated.
  if started.ok or not batch["provider_authorisation_id"] or not _is_stale_authorisation_refusal(started):
    return started
  return await _recreate_after_expired_signing(ctx, provider, party, next_, plan.method, ret, started)


def _is_stale_authorisation_refusal(outcome: OperationOutcome) -> bool:
  """A signing start the bank refused outright (FORMAT_ERROR, or any 400) on payments that already had an authorisation: Open Payments
  does not start a second authorisation on a payment whose first one expired or was cancelled. Not a retryable failure, not one signing
  can never fix (those cancelled the payments already), not an unknown outcome."""
  details = outcome.details or {}
  return details.get("signing_start_refused") is True and (details.get("provider_code") == "FORMAT_ERROR" or details.get("http_status") == 400)


async def _recreate_after_expired_signing(
  ctx: OperationContext,
  provider: PaymentInitiationProvider,
  party: PaymentPartyContext,
  expired: Row,
  method: SigningMethod,
  ret: _ReturnOrigin | None,
  refusal: OperationOutcome,
) -> OperationOutcome:
  """Sign again after the bank let a BankID expire: a new authorisation on the same payment is refused, so each payment still waiting is
  cancelled at the bank and its order released (a confirmed cancel only, as everywhere), the released orders are claimed again under a new
  signing, and new payments are created for them under new idempotency keys (_create_attempts) and signed. A cancel the bank does not
  confirm holds its order for a person; nothing is then recreated, and the person sees the refusal. The recreate is on the record: one
  event per order in the new signing, naming the previous signing and payment."""
  provider_code = refusal.details["provider_code"]
  ctx.log.warning("bank refused a new authorisation on signed-before payments; recreating them", batchId=str(expired["id"]), code=provider_code)
  stopped = await _stop_signing(ctx, provider, party, expired["id"], "SIGNING_EXPIRED")
  if stopped.kept or not stopped.released:
    # The bank did not confirm every cancel: those orders wait for a person, nothing new is made.
    return replace(refusal, details={**refusal.details, "held_for_person": [str(id_) for id_ in stopped.kept], "recreated": False})

  previous = {r["order"]["id"]: r["providerPaymentId"] for r in stopped.released}
  claimed = await claim_payment_orders_for_signing(ctx.session, ctx.company_id, list(previous), provider.id, ctx.user_id)
  if not claimed["ok"]:
    return _refused(
      _CLAIM_CODES.get(claimed["code"], "PAYMENT_ORDERS_WRONG_STATUS"),
      {"claim_code": claimed["code"], "claim_details": claimed["details"], "recreated": False},
    )
  batch, orders = claimed["batch"], claimed["orders"]
  await log_payment_order_events(
    ctx.session,
    [
      _event(
        ctx,
        "recreated_after_expired_signing",
        batch=batch["id"],
        order=order["id"],
        from_status="approved",
        to_status="submitted",
        detail={"previous_batch_id": str(expired["id"]), "previous_provider_payment_id": previous.get(order["id"]), "provider_code": provider_code},
      )
      for order in orders
    ],
    ctx.log,
  )
  await keep_written(ctx.session)
  return await _send_and_sign(ctx, provider, party, batch, orders, method, ret)


# ── the second signature ────────────────────────────────────────────────────────────────────────────────────────


async def start_second_signature(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """startSecondSignature over `{batchId, method, signer, returnOrigin, returnPath}`: the second signature at a bank that takes it through
  the API (order_second_signature): the first BankID left the payments waiting for another signatory, who signs the same basket (or
  payment) through a new authorisation under their own PSU-ID. Each payment is read at the bank first (signed in the online bank
  meanwhile, or refused); BankID starts only while one still waits. The batch stays awaiting_second_signer and its current-signing columns
  name this attempt (_second_signature_open), so the poll follows it. Nothing is created or cancelled here, and a refusal leaves the
  payments where they were: the first signature stands, and this or another signatory signs again."""
  session = ctx.session
  provider = await initiation_provider.get_payment_initiation_provider(ctx.company_id)
  if provider is None:
    return _refused("PAYMENTS_UNAVAILABLE")
  loaded = await _load_batch(ctx, input_["batchId"])
  if loaded is None:
    return _refused("PAYMENT_ORDER_NOT_FOUND")
  batch, batch_id = loaded.batch, loaded.batch["id"]
  if batch["status"] != "awaiting_second_signer":
    return _refused("PAYMENT_SIGNING_NOT_ACTIVE")
  waiting = [o for o in loaded.orders if _awaits_second_signer(o)]
  if not waiting:
    return _refused("PAYMENT_SIGNING_NOTHING_TO_SIGN")
  waiting_ids = [str(o["id"]) for o in waiting]
  if not second_signature_here(waiting_ids, await second_signature_via_api(session, ctx.company_id, waiting_ids)):
    return _refused("PAYMENT_SECOND_SIGNATURE_IN_ONLINE_BANK")

  # The other signatory signs with their own number, typed or on file; the payments' own calls keep the PSU-ID they were created with.
  signing = await build_party_context(ctx, waiting[0], input_["signer"], require_signer=True)
  if not signing["ok"]:
    return signing["outcome"]
  owner = await build_party_context(ctx, waiting[0], input_["signer"], batch_id=batch_id)
  if not owner["ok"]:
    return owner["outcome"]
  # That kept number names the first signatory, and the bank waits for another (both are 12 digits: every source goes through
  # normalize_signer_personal_number).
  if owner["storedPsu"] and owner["ctx"]["signerPersonalNumber"] == signing["ctx"]["signerPersonalNumber"]:
    return _refused("PAYMENT_SECOND_SIGNER_SAME_PERSON")
  plan = await _plan_signing(provider, signing["ctx"], batch["order_count"], input_["method"])
  if isinstance(plan, OperationOutcome):
    return plan
  ret = _return_origin(input_)
  if plan.method == "redirect" and ret is None:
    return _RETURN_ORIGIN_REQUIRED

  # Where each payment stands now.
  for order in waiting:
    try:
      await _read_and_apply(ctx, provider, owner["ctx"], order)
    except Exception as e:
      # Not knowing where a payment stands holds the signature.
      return _refused(_read_failure(e), {"provider_code": _error_code_of(e), "payment_order_id": str(order["id"])})
  current = await _load_batch(ctx, batch_id) or loaded
  if not any(_awaits_second_signer(o) for o in current.orders):
    # Signed in the online bank meanwhile, or refused: the signing is over.
    statuses = [o["status"] for o in current.orders if o["provider_payment_id"]]
    return _ok(await _end_second_signature(ctx, current, statuses, None))
  target = signing_target_of(current.batch, current.orders)
  if target is None:
    return _refused("PAYMENT_SIGNING_NOT_ACTIVE")

  try:
    started = await provider.start_signing(_plan_party(signing["ctx"], plan), target, plan.method, _signing_redirect(plan.method, ret, batch_id))
  except Exception as e:
    code = _error_code_of(e)
    ctx.log.warning("second signature did not start", batchId=str(batch_id), code=code)
    if isinstance(e, PaymentProviderError) and e.outcome_unknown:
      # A BankID request may already be on the signatory's phone; the status sync reads what the bank decides.
      return _refused("PAYMENT_PROVIDER_UNAVAILABLE", {"provider_code": code, "outcome_unknown": True})
    return _refused(_start_failure(e), {"provider_code": code, "http_status": _http_status_of(e)})

  # This attempt is the signing's current one; a start that raced it wins or loses as a whole.
  read = {**current.batch, "status": "awaiting_second_signer"}
  updated = await _claim_authorisation(ctx, read, started, "awaiting_second_signer")
  if updated is None:
    return _refused("PAYMENT_ORDERS_WRONG_STATUS")
  detail = {"method": started["method"], "second_signature": True}
  await log_payment_order_events(session, [_event(ctx, "signing_started", batch=batch_id, detail=detail)], ctx.log)
  return _ok(_second_signature_view(updated, current.orders, started["challenge"], started.get("step")))


# ── the poll ────────────────────────────────────────────────────────────────────────────────────────────────────


def _polled_challenge(challenge: SigningChallenge | None) -> SigningChallenge | None:
  """What a poll has to show. The bank's own page is linked once, by the start, under a state of its own; a poll never carries that link,
  so a redirect challenge without one is no challenge: the screen keeps the link it has. Answered as it came, the first poll a second after
  the start replaced the link with nothing, and the person was left waiting for a bank they could not reach (crm#1282)."""
  return None if challenge and challenge["approach"] == "redirect" and not challenge["redirectUrl"] else challenge


async def poll_payment_signing(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """pollPaymentSigning over `{batchId, signer}`."""
  outcome = await _poll_signing_as_it_stands(ctx, input_)
  return replace(outcome, data=await _with_second_signature(ctx, outcome.data)) if outcome.ok else outcome


async def _poll_signing_as_it_stands(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  session, signer = ctx.session, input_["signer"]
  provider = await initiation_provider.get_payment_initiation_provider(ctx.company_id)
  if provider is None:
    return _refused("PAYMENTS_UNAVAILABLE")
  loaded = await _load_batch(ctx, input_["batchId"])
  if loaded is None:
    return _refused("PAYMENT_ORDER_NOT_FOUND")
  batch, orders, batch_id = loaded.batch, loaded.orders, loaded.batch["id"]
  # The QR code and the autostart token belong to the person signing; anyone else sees where the signing stands, and does not drive it.
  if batch["signer_user_id"] and batch["signer_user_id"] != ctx.user_id:
    return _ok(_view(batch, orders))
  if _second_signature_open(batch):
    return await _poll_second_signature(ctx, provider, loaded, signer)
  if batch["status"] != "awaiting_signature" or not batch["provider_authorisation_id"]:
    confirming = _confirming_at_bank(batch, orders)
    return await _follow_bank_confirmation(ctx, provider, loaded, confirming, signer) if confirming else _ok(_view(batch, orders))
  target = signing_target_of(batch, orders)
  if target is None:
    return _refused("PAYMENT_SIGNING_NOT_ACTIVE")
  party = await build_party_context(ctx, orders[0], signer, batch_id=batch_id)
  if not party["ok"]:
    return party["outcome"]

  try:
    progress = await provider.poll_signing(party["ctx"], target, batch["provider_authorisation_id"], batch["signing_method"] or "qr")
  except Exception as e:
    return _refused(_read_failure(e), {"provider_code": _error_code_of(e)})
  if progress["state"] == "pending":
    return _ok(_view(batch, orders, _polled_challenge(progress["challenge"]), None, progress.get("step")))

  if progress["state"] == "failed":
    # Nobody signed: the payments are cancelled at the bank and the orders let go (end_failed_signing). Left at the bank they would read as
    # in payment and count as sent, and Open Payments takes no second BankID on them anyway (_recreate_after_expired_signing). The code
    # decides only what the screen offers: a cancelled, abandoned or expired BankID signs the released orders anew in a new signing; a
    # permanent failure does not.
    code = "SCA_FAILED" if progress["failureCode"] is None else progress["failureCode"]
    attempt = {"batchId": batch_id, "authorisationId": batch["provider_authorisation_id"]}
    failure = {"reason": code, "detail": {"code": code, "stage": "signing"}}
    stopped = await end_failed_signing(session, _actor(ctx), ctx.company_id, provider, party["ctx"], attempt, orders, failure)
    after = await _load_batch(ctx, batch_id) or loaded
    anew = stopped is not None and not stopped.kept and code not in PERMANENT_SIGNING_FAILURES
    return _ok({**_view(after.batch, after.orders, None, code), "sign_anew": [str(r["order"]["id"]) for r in stopped.released] if stopped and anew else []})

  # Finalised. The signing, not the payment status, says it succeeded; now read where each payment stands (a second signer, accepted,
  # executed).
  statuses: list[str] = []
  for order in orders:
    if not order["provider_payment_id"]:
      continue
    try:
      statuses.append(await _read_and_apply(ctx, provider, party["ctx"], order))
    except Exception as e:
      ctx.log.warning("payment status after signing could not be read", orderId=str(order["id"]), code=_error_code_of(e))
      statuses.append(order["status"])
  await write_quietly(
    session,
    """
      UPDATE payment_order_batches SET status = :status, signed_at = clock_timestamp()
       WHERE id = :id AND company_id = :c AND status = 'awaiting_signature' AND provider_authorisation_id = :authorisation
    """,
    {"id": batch_id, "c": ctx.company_id, "status": _finished_signing_status(statuses), "authorisation": batch["provider_authorisation_id"]},
  )
  await keep_written(session)
  # A payment the bank still answers RCVD for is signed all the same: the poll keeps reading it for a while (_follow_bank_confirmation).
  return _ok(await _finished_view(ctx, loaded))


async def _finished_view(ctx: OperationContext, loaded: _Loaded) -> Row:
  after = await _load_batch(ctx, loaded.batch["id"]) or loaded
  return _view(after.batch, after.orders, follow_up=bool(_confirming_at_bank(after.batch, after.orders)))


async def _poll_second_signature(ctx: OperationContext, provider: PaymentInitiationProvider, loaded: _Loaded, signer: Mapping[str, Any]) -> OperationOutcome:
  """The poll of a second signature (_second_signature_open). The authorisation is the other signatory's, asked with their number; once it
  finalised, each payment that waited is read with the PSU-ID it was created with and the signing ends where they stand
  (_finished_signing_status: still waiting while the bank wants yet another signatory). Pending reads as a signing in progress. A failed
  one leaves everything where it was, the first signature included: this or another signatory signs again."""
  batch, orders, batch_id = loaded.batch, loaded.orders, loaded.batch["id"]
  authorisation = batch["provider_authorisation_id"]
  target = signing_target_of(batch, orders)
  if target is None:
    return _refused("PAYMENT_SIGNING_NOT_ACTIVE")
  signing = await build_party_context(ctx, orders[0], signer)
  if not signing["ok"]:
    return signing["outcome"]

  try:
    progress = await provider.poll_signing(signing["ctx"], target, authorisation, batch["signing_method"] or "qr")
  except Exception as e:
    return _refused(_read_failure(e), {"provider_code": _error_code_of(e)})
  if progress["state"] == "pending":
    return _ok(_second_signature_view(batch, orders, _polled_challenge(progress["challenge"]), progress.get("step")))
  if progress["state"] == "failed":
    code = "SCA_FAILED" if progress["failureCode"] is None else progress["failureCode"]
    # The attempt is over and the bank is not asked about it again. Only this attempt, never a newer one.
    closed = await write_quietly(
      ctx.session,
      """
        UPDATE payment_order_batches SET signing_started_at = NULL
         WHERE id = :id AND company_id = :c AND status = 'awaiting_second_signer' AND provider_authorisation_id = :authorisation
      """,
      {"id": batch_id, "c": ctx.company_id, "authorisation": authorisation},
    )
    if closed == 1:
      event = _event(ctx, "error", batch=batch_id, detail={"code": code, "stage": "second_signature"})
      await log_payment_order_events(ctx.session, [event], ctx.log)
    return _ok(_view(batch, orders, None, code))

  owner = await build_party_context(ctx, orders[0], signer, batch_id=batch_id)
  if not owner["ok"]:
    return owner["outcome"]
  statuses: list[str] = []
  for order in orders:
    if not order["provider_payment_id"]:
      continue
    if not _awaits_second_signer(order):
      statuses.append(order["status"])
      continue
    try:
      statuses.append(await _read_and_apply(ctx, provider, owner["ctx"], order))
    except Exception as e:
      ctx.log.warning("payment status after the second signature could not be read", orderId=str(order["id"]), code=_error_code_of(e))
      statuses.append(order["status"])
  return _ok(await _end_second_signature(ctx, loaded, statuses, authorisation))


async def _end_second_signature(ctx: OperationContext, loaded: _Loaded, statuses: Sequence[str], authorisation: str | None) -> Row:
  """A signing that waited for another signatory, ended where its payments stand (_finished_signing_status: still waiting while the bank
  wants yet another), and read back for the screen. With an authorisation, only while that is still the signing's current one."""
  batch_id = loaded.batch["id"]
  try:
    async with ctx.session.begin_nested():
      await ctx.session.execute(
        text("""
          UPDATE payment_order_batches SET status = :status, signed_at = clock_timestamp()
           WHERE id = :id AND company_id = :c AND status = 'awaiting_second_signer'
             AND (CAST(:authorisation AS text) IS NULL OR provider_authorisation_id = :authorisation)
        """),
        {"id": batch_id, "c": ctx.company_id, "status": _finished_signing_status(statuses), "authorisation": authorisation},
      )
  except DBAPIError as e:
    # The read back below shows where the batch really stands; the status sync reads the payments again.
    ctx.log.exception("second signature could not end its signing", error=pg_error_message(e), batchId=str(batch_id))
  after = await _load_batch(ctx, batch_id) or loaded
  return _view(after.batch, after.orders)


async def _follow_bank_confirmation(
  ctx: OperationContext, provider: PaymentInitiationProvider, loaded: _Loaded, confirming: Sequence[Row], signer: Mapping[str, Any]
) -> OperationOutcome:
  """A finished signing whose bank has not confirmed every payment yet: one of a basket may answer RCVD for minutes after a finalised
  BankID (crm desk #1267). Each poll within FOLLOW_BANK_CONFIRMATION reads those payments again and applies what the bank answers. RCVD
  still moves nothing (apply_provider_state); past the window the status sync follows them."""
  party = await build_party_context(ctx, confirming[0], signer, batch_id=loaded.batch["id"])
  if not party["ok"]:
    # Not able to ask now: the status sync follows the payments instead.
    return _ok(_view(loaded.batch, loaded.orders))
  for order in confirming:
    try:
      await _read_and_apply(ctx, provider, party["ctx"], order)
    except Exception as e:
      ctx.log.warning("payment status after signing could not be read again", orderId=str(order["id"]), code=_error_code_of(e))
  return _ok(await _finished_view(ctx, loaded))
