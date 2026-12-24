"""The payment signing link's routes (ports of src/app/api/betala/[token]/**, banking.api.10): the firmatecknare signs bank
payments from a link, without a Fortknox login.

  GET  /betala/{token}                        the basket
  GET  /betala/{token}/page                   what the page opens on (the server half of app/betala/[token]/page.tsx)
  POST /betala/{token}/signing                send the payments to the bank and start BankID
  POST /betala/{token}/signing/{id}/poll      where BankID stands; a finalised signing consumes the link
  POST /betala/{token}/signing/{id}/restart   BankID again on payments that wait unsigned at the bank

The token is the authentication (order_signing_link_route); the signing calls are the session routes' own service
functions.
"""

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.agent import service as operations
from api.common.invariants.uuid import is_uuid
from api.common.validate import ValidationFailed, validate_body
from api.companies import trusted_origin
from api.invoices.service import OperationOutcome
from api.transactions.bank_feed_invite_route import typed_personal_number
from api.transactions.endpoints import router
from api.transactions.payments import order_signing, order_switched_on
from api.transactions.payments.order_signing_link_route import SigningLinkRouteContext, with_signing_link_token
from api.transactions.payments.order_signing_links import (
  consume_payment_signing_link,
  describe_payment_signing_link,
  load_signing_link_basket,
  record_signing_link_batch,
  signing_belongs_to_link,
  signing_link_done,
)
from api.transactions.payments.schemas import SigningMethodSchema, SigningPollSchema


def _answer(outcome: OperationOutcome, ctx: SigningLinkRouteContext) -> Response:
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  return JSONResponse(jsonable_encoder({"data": outcome.preview if outcome.dry_run else outcome.data}))


async def _return_origin(ctx: SigningLinkRouteContext) -> str:
  return await trusted_origin.resolve_request_app_origin(ctx.request, on_lookup_failure="canonical", session=ctx.session)


async def _attempt(ctx: SigningLinkRouteContext, work: Callable[[], Awaitable[None]], failed: Callable[[Exception], Any]) -> None:
  """A write on the link the answer does not wait for: the bank has the signing either way."""
  try:
    async with ctx.session.begin_nested():
      await work()
  except Exception as e:
    failed(e)


async def _follow_batch(ctx: SigningLinkRouteContext, batch_id: str) -> None:
  """The signing is the link's from now on: a reopened link resumes it. A failed write costs nothing the poll cannot recover
  (signing_belongs_to_link)."""
  await _attempt(
    ctx,
    lambda: record_signing_link_batch(ctx.session, ctx.link["id"], batch_id),
    lambda e: ctx.log.warning("payment signing link batch not recorded", message=str(e)),
  )


@router.get("/betala/{token}", summary="Get the basket of a payment signing link", response_model=None)
@with_signing_link_token("payment_signing_link.read", stage="follow_up")
async def get_basket(ctx: SigningLinkRouteContext) -> Response:
  """Who asked and for which company, the note, each payment, the bank and account paying, the total, where the link's
  signing stands and the state (ready, in_signing, second_signature, done, changed). Answers for a short while after the
  signing consumed the link, so the last screen can reload."""
  return JSONResponse(jsonable_encoder({"data": await describe_payment_signing_link(ctx.session, ctx.link)}))


@router.get("/betala/{token}/page", summary="Get the page of a payment signing link", response_model=None)
@with_signing_link_token("payment_signing_link.page", stage="follow_up")
async def get_signing_link_page(ctx: SigningLinkRouteContext) -> Response:
  """`status` is the page's branch: `not_switched_on` (the company may not pay through the bank right now) or `ok` with the
  basket as GET /betala/{token} answers it. A link its signing consumed still opens on the done screen for a short while,
  whatever the door says. A link that opens nothing is the token routes' 404."""
  door = await order_switched_on.open_payments_door(ctx.op)
  if not door["ok"] and not ctx.link["consumed_at"]:
    return JSONResponse({"data": {"status": "not_switched_on"}})
  return JSONResponse(jsonable_encoder({"data": {"status": "ok", "link": await describe_payment_signing_link(ctx.session, ctx.link)}}))


@router.post("/betala/{token}/signing", summary="Start signing from a payment signing link", response_model=None)
@with_signing_link_token("payment_signing.start", stage="open")
async def start_link_signing(ctx: SigningLinkRouteContext) -> Response:
  """Acts as the sender for the company of the link. Refused with PAYMENT_SIGNING_LINK_ORDERS_CHANGED when any order left
  'approved' since the link was made. A link that asks for the second signature starts the other signatory's BankID on its
  signing instead. A bank that signs on its own page sends the browser back to this link."""
  try:
    body = await validate_body(ctx.request, SigningMethodSchema)
  except ValidationFailed as failed:
    return failed.response
  personal_number = typed_personal_number(body.personal_number)
  if personal_number is None:
    return ctx.signer_required()
  basket = await load_signing_link_basket(ctx.session, ctx.link)
  second = basket["state"] == "second_signature" and ctx.link["batch_id"]
  if not second and basket["state"] != "ready":
    return _answer(OperationOutcome(ok=False, code="PAYMENT_SIGNING_LINK_ORDERS_CHANGED", details={"state": basket["state"]}), ctx)
  how = {
    "method": body.method,
    "signer": ctx.signer(personal_number, body.psu_authoriser_id),
    "returnOrigin": await _return_origin(ctx),
    "returnPath": ctx.return_path,
  }
  if second:
    return _answer(await order_signing.start_second_signature(ctx.op, {"batchId": ctx.link["batch_id"], **how}), ctx)
  outcome = await order_signing.start_payment_signing(ctx.op, {"orderIds": ctx.link["order_ids"], **how})
  if outcome.ok and not outcome.dry_run:
    await _follow_batch(ctx, outcome.data["batch_id"])
  return _answer(outcome, ctx)


async def _own_signing(ctx: SigningLinkRouteContext, signing_id: str) -> bool:
  return is_uuid(signing_id) and await signing_belongs_to_link(ctx.session, ctx.link, signing_id)


@router.post("/betala/{token}/signing/{signing_id}/poll", summary="Poll a signing of a payment signing link", response_model=None)
@with_signing_link_token("payment_signing.poll", stage="follow_up", limiter="poll")
async def poll_link_signing(ctx: SigningLinkRouteContext, signing_id: str) -> Response:
  """Once a second while BankID runs; a POST, so the personnummer never rides in a URL. Only the link's own signing answers.
  A finalised signing consumes the link; a failed second signature leaves it open for another try."""
  if not await _own_signing(ctx, signing_id):
    return _answer(OperationOutcome(ok=False, code="NOT_FOUND"), ctx)
  try:
    body = await validate_body(ctx.request, SigningPollSchema)
  except ValidationFailed as failed:
    return failed.response
  personal_number = typed_personal_number(body.personal_number)
  if personal_number is None:
    return ctx.signer_required()
  outcome = await order_signing.poll_payment_signing(ctx.op, {"batchId": signing_id, "signer": ctx.signer(personal_number, body.psu_authoriser_id)})
  if outcome.ok and not outcome.dry_run and not ctx.link["consumed_at"] and signing_link_done(outcome.data):
    await _attempt(
      ctx,
      lambda: consume_payment_signing_link(ctx.session, ctx.link["id"]),
      lambda e: ctx.log.error("payment signing link not consumed after its signing finalised", error=str(e)),
    )
  return _answer(outcome, ctx)


@router.post("/betala/{token}/signing/{signing_id}/restart", summary="Restart a signing of a payment signing link", response_model=None)
@with_signing_link_token("payment_signing.restart", stage="open")
async def restart_link_signing(ctx: SigningLinkRouteContext, signing_id: str) -> Response:
  """BankID again on a signing of the link whose payments wait unsigned at the bank. The signing may move to a new batch over
  the same payments: the link follows it."""
  if not await _own_signing(ctx, signing_id):
    return _answer(OperationOutcome(ok=False, code="NOT_FOUND"), ctx)
  try:
    body = await validate_body(ctx.request, SigningMethodSchema)
  except ValidationFailed as failed:
    return failed.response
  personal_number = typed_personal_number(body.personal_number)
  if personal_number is None:
    return ctx.signer_required()
  outcome = await order_signing.restart_payment_signing(
    ctx.op,
    {
      "batchId": signing_id,
      "method": body.method,
      "signer": ctx.signer(personal_number, body.psu_authoriser_id),
      "returnOrigin": await _return_origin(ctx),
      "returnPath": ctx.return_path,
    },
  )
  if outcome.ok and not outcome.dry_run and outcome.data["batch_id"] != ctx.link["batch_id"]:
    await _follow_batch(ctx, outcome.data["batch_id"])
  return _answer(outcome, ctx)
