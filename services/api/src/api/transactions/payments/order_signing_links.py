"""The payment signing link, "Be någon annan signera" (port of src/lib/payments/orders/signing-links.ts, ported early by
banking.api.10): the person who prepared and approved bank payments, a byrå member, an admin or an agent whose request a
person approved, sends the company's firmatecknare a signed, expiring link. The firmatecknare opens /betala/<token> without
a Fortknox login, sees the basket and signs it with BankID.

The posture of the signatory link for a bank consent (bank_feed_invites, /koppla/<token>): the token IS the authentication
on the public surface, so it is a credential (32 random bytes, sha256-hashed at rest, the clear token only in the URL and
the mail), valid PAYMENT_SIGNING_LINK_TTL_HOURS, consumed when the signing finalises. The token routes run the SAME signing
functions as the session routes (order_signing), acting as the person who sent the link for the company of the link; the
personnummer the firmatecknare types goes to the bank, is never stored, and the sender's own number on file never names the
signer's BankID (lookupOnFile False).

A link covers exactly the orders it names, all approved, from one account and in one currency when it was made. If any of
them leaves 'approved' by another way (cancelled, signed elsewhere, un-approved) the page says so and nothing is signed: the
claim under lock in claim_payment_orders_for_signing is the last word, link_state() the page's first.

A link may instead ask for the second signature: the orders of one signing the bank holds for another signatory, at a bank
that takes that signature through the API (order_second_signature). The link names that signing from the start, and the page
signs it with start_second_signature.
"""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from urllib.parse import quote
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.service import COMPANY_ADMIN_ROLES
from api.auth import service as auth_service
from api.bookkeeping.rows import pg_row
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.invoices.service import OperationOutcome
from api.mailer import brand_sender, send_payment_signing_request
from api.money import sum_ore
from api.transactions.bank_feed_invites import describe_invite, generate_invite_token, hash_invite_token, is_valid_invite_token_format, iso_ms
from api.transactions.operation_context import OperationContext
from api.transactions.payments import order_second_signature, order_switched_on
from api.transactions.payments.supplier_payee import format_payee_label

PAYMENT_SIGNING_LINK_TTL_HOURS = 72

CONSUMED_SIGNING_LINK_GRACE_MS = 60 * 60 * 1000
"""Finalising the signing consumes the link, but the same sitting still reads the basket and the last poll: those keep
answering for this long after."""

SIGNING_LINK_NOTE_MAX = 500

_WS = js_re(r"\s")

# Named columns, never token_hash.
_LINK_COLUMNS = (
  "id, company_id, created_by, recipient_email, note, order_ids, total_amount, currency, expires_at, mail_sent_at, batch_id, consumed_at, "
  + "cancelled_at, created_at"
)
_ORDER_COLUMNS = (
  "id, user_id, status, batch_id, amount, currency, cash_account_id, requested_execution_date, payee_type, payee_bankgiro, payee_plusgiro, "
  + "payee_clearing, payee_account, payee_iban, payee_name, reference_type, reference, outcome_unknown_at, created_at, debtor_snapshot"
)


def signing_link_path(token: str) -> str:
  """signingLinkPath: the page of a link, `/betala/<token>`; also where a signing on the bank's own page comes back."""
  return f"/betala/{quote(token, safe='')}"


def signing_link_url(base_url: str, token: str) -> str:
  return f"{base_url.rstrip('/')}{signing_link_path(token)}"


def signing_link_expires_at(now: datetime | None = None) -> datetime:
  return (now or datetime.now(UTC)) + timedelta(hours=PAYMENT_SIGNING_LINK_TTL_HOURS)


async def _load_link_orders(session: AsyncSession, company_id: UUID, ids: Sequence[str]) -> list[dict[str, Any]]:
  rows = await session.execute(
    text(f"SELECT {_ORDER_COLUMNS} FROM payment_orders WHERE company_id = :c AND id IN :ids ORDER BY created_at")
    .bindparams(bindparam("ids", expanding=True))
    .columns(debtor_snapshot=JSONB),
    {"c": company_id, "ids": [UUID(i) for i in ids]},
  )
  return [{**pg_row(row), "amount": row["amount"]} for row in rows.mappings()]


async def _sender_refusal(ctx: OperationContext, orders: Sequence[Mapping[str, Any]]) -> OperationOutcome | None:
  """senderRefusal: who may send a link: an owner or an admin, or the person who prepared every order in it. A viewer
  never; another member only for their own orders."""
  role = await auth_service.get_company_role(ctx.session, ctx.user_id, company_id=ctx.company_id)
  if role.ok and role.role in COMPANY_ADMIN_ROLES:
    return None
  if role.ok and role.role != "viewer" and orders and all(o["user_id"] == str(ctx.user_id) for o in orders):
    return None
  return OperationOutcome(
    ok=False,
    code="FORBIDDEN",
    message_sv="Bara företagets ägare, en administratör eller den som förberedde betalningarna kan be någon annan signera dem.",
    details={"required_roles": list(COMPANY_ADMIN_ROLES), "or": "preparer_of_every_order"},
  )


async def _open_links_covering(session: AsyncSession, company_id: UUID, ids: Sequence[str], now: datetime) -> list[str]:
  """openLinksCovering: the open links of the company that cover any of these orders."""
  rows = await session.execute(
    text("""
      SELECT id FROM payment_signing_links
      WHERE company_id = :c AND consumed_at IS NULL AND cancelled_at IS NULL AND expires_at > :now AND order_ids && CAST(:ids AS uuid[])
    """),
    {"c": company_id, "now": now, "ids": [UUID(i) for i in ids]},
  )
  return [str(link_id) for link_id in rows.scalars()]


def _second_signature_batch_of(orders: Sequence[Mapping[str, Any]]) -> str | None:
  """The one signing every order waits in for another signatory, or None."""
  batch_id = orders[0]["batch_id"] if orders else None
  waits = all(o["status"] == "awaiting_second_signer" and o["batch_id"] == batch_id and not o["outcome_unknown_at"] for o in orders)
  return batch_id if batch_id and waits else None


async def _check_basket(ctx: OperationContext, input_: Mapping[str, Any]) -> dict[str, Any] | OperationOutcome:
  """checkBasket: every rule a link is made under, shared by the mint and its dry run: bank payments switched on, the orders
  the company's, the sender allowed, every order approved (or all of one signing waiting for a second signatory the bank
  takes through the API) and from one account in one currency, no other open link over any of them. Answers `{ids, orders,
  total, currency, second_signature_batch_id}`."""

  def refused(code: str, details: Any = None) -> OperationOutcome:
    return OperationOutcome(ok=False, code=code, details=details)

  ids = list(dict.fromkeys(str(i).lower() for i in input_["orderIds"]))
  if not ids:
    return refused("PAYMENT_ORDERS_EMPTY_SELECTION")
  if len(ids) > 100:
    return refused("VALIDATION_ERROR", {"field": "payment_order_ids", "max": 100})
  if len(js_trim(input_.get("note") or "").encode("utf-16-le", "surrogatepass")) // 2 > SIGNING_LINK_NOTE_MAX:
    return refused("VALIDATION_ERROR", {"field": "note", "max": SIGNING_LINK_NOTE_MAX})
  door = await order_switched_on.open_payments_door(ctx)
  if not door["ok"]:
    return refused("PAYMENTS_UNAVAILABLE", {"reason": door["reason"]})

  orders = await _load_link_orders(ctx.session, ctx.company_id, ids)
  if len(orders) != len(ids):
    return refused("PAYMENT_ORDER_NOT_FOUND")
  refusal = await _sender_refusal(ctx, orders)
  if refusal is not None:
    return refusal
  second_signature_batch_id = _second_signature_batch_of(orders)
  if second_signature_batch_id is not None:
    in_signing = await ctx.session.execute(
      text("SELECT id FROM payment_orders WHERE company_id = :c AND batch_id = :b AND status = 'awaiting_second_signer'"),
      {"c": ctx.company_id, "b": UUID(second_signature_batch_id)},
    )
    via_api = await order_second_signature.second_signature_via_api(ctx.session, ctx.company_id, ids)
    # The second signature signs the whole basket: the page shows every payment in it that waits.
    missing = [str(order_id) for order_id in in_signing.scalars() if str(order_id) not in ids]
    if missing:
      return refused("PAYMENT_ORDERS_WRONG_STATUS", {"reason": "second_signature_names_every_payment", "missing": missing})
    # A bank that takes the second signature in its online bank has nothing to sign on the page.
    if not order_second_signature.second_signature_here(ids, via_api):
      return refused("PAYMENT_SECOND_SIGNATURE_IN_ONLINE_BANK")
  else:
    not_approved = [o for o in orders if o["status"] != "approved" or o["outcome_unknown_at"]]
    if not_approved:
      return refused("PAYMENT_ORDERS_WRONG_STATUS", {"orders": [{"id": o["id"], "status": o["status"]} for o in not_approved]})
  if len({o["cash_account_id"] for o in orders}) > 1:
    return refused("PAYMENT_ORDERS_MIXED_ACCOUNTS")
  if len({o["currency"] for o in orders}) > 1:
    return refused("PAYMENT_ORDERS_MIXED_CURRENCY")
  open_links = await _open_links_covering(ctx.session, ctx.company_id, ids, input_.get("now") or datetime.now(UTC))
  if open_links:
    return refused("PAYMENT_SIGNING_LINK_ALREADY_OPEN", {"signing_link_ids": open_links})
  return {
    "ids": ids,
    "orders": orders,
    "total": sum_ore(o["amount"] for o in orders),
    "currency": orders[0]["currency"],
    "second_signature_batch_id": second_signature_batch_id,
  }


def _normalized_email(value: str | None) -> str | None:
  return js_trim(value or "").lower() or None


def _normalized_note(value: str | None) -> str | None:
  return js_trim(value or "") or None


async def issue_payment_signing_link(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """issuePaymentSigningLink over `{orderIds, recipientEmail?, note?, now?}`: create a signing link for approved orders and,
  when a recipient is given, mail it: the one path behind the session route, the v1 door and the approval of an agent's
  request. The URL base is the brand of the company. Answers `{signing_link_id, url, expires_at, email_sent, order_count,
  total_amount, currency}`."""
  basket = await _check_basket(ctx, input_)
  if isinstance(basket, OperationOutcome):
    return basket
  token, token_hash = generate_invite_token()
  expires_at = signing_link_expires_at(input_.get("now"))
  recipient = _normalized_email(input_.get("recipientEmail"))
  note = _normalized_note(input_.get("note"))
  # The signing whose second signature the link asks for; a link over approved orders records its own when it starts one.
  batch_id = basket["second_signature_batch_id"]
  try:
    async with ctx.session.begin_nested():
      link_id = (
        await ctx.session.execute(
          text("""
            INSERT INTO payment_signing_links
              (company_id, created_by, token_hash, recipient_email, note, order_ids, total_amount, currency, expires_at, batch_id)
            VALUES (:c, :u, :h, :e, :n, CAST(:ids AS uuid[]), :total, :currency, :x, :b) RETURNING id
          """),
          {
            "c": ctx.company_id,
            "u": ctx.user_id,
            "h": token_hash,
            "e": recipient,
            "n": note,
            "ids": [UUID(i) for i in basket["ids"]],
            "total": basket["total"],
            "currency": basket["currency"],
            "x": expires_at,
            "b": UUID(batch_id) if batch_id else None,
          },
        )
      ).scalar_one()
  except Exception as e:
    return OperationOutcome(ok=False, code="INTERNAL_ERROR", error=e)
  url = signing_link_url(await brand_sender.get_base_url_for_company(ctx.company_id), token)

  email_sent = False
  if recipient:
    company_name, requester = await describe_sender(ctx.session, {"company_id": ctx.company_id, "created_by": ctx.user_id})
    email_sent = await send_payment_signing_request.send_payment_signing_request_mail(
      company_id=ctx.company_id,
      company_name=company_name,
      requester=requester,
      order_count=len(basket["orders"]),
      total_amount=basket["total"],
      currency=basket["currency"],
      email=recipient,
      url=url,
      expires_at=iso_ms(expires_at),
      note=note,
      log=ctx.log,
    )
    if email_sent:
      try:
        async with ctx.session.begin_nested():
          await mark_signing_link_mailed(ctx.session, link_id)
      except Exception as e:
        ctx.log.warning("payment signing link mail not logged on the row", message=str(e))
  return OperationOutcome(
    ok=True,
    created=True,
    data={
      "signing_link_id": str(link_id),
      "url": url,
      "expires_at": iso_ms(expires_at),
      "email_sent": email_sent,
      "order_count": len(basket["orders"]),
      "total_amount": basket["total"],
      "currency": basket["currency"],
    },
  )


async def preview_payment_signing_link(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """previewPaymentSigningLink: what issue_payment_signing_link would do, with every rule it applies and nothing minted: the
  staging preview an approver reads and the ?dry_run=true answer. The URL is the credential, so it exists only after the
  real call."""
  basket = await _check_basket(ctx, input_)
  if isinstance(basket, OperationOutcome):
    return basket
  recipient = _normalized_email(input_.get("recipientEmail"))
  return OperationOutcome(
    ok=True,
    dry_run=True,
    preview={
      "payment_order_ids": basket["ids"],
      "order_count": len(basket["orders"]),
      "total_amount": basket["total"],
      "currency": basket["currency"],
      "payees": [o["payee_name"] for o in basket["orders"]],
      "second_signature": basket["second_signature_batch_id"] is not None,
      "recipient_email": recipient,
      "email_will_be_sent": recipient is not None,
      "note": _normalized_note(input_.get("note")),
      "valid_hours": PAYMENT_SIGNING_LINK_TTL_HOURS,
      "url": None,
    },
  )


type SigningLinkRefusal = Literal["invalid_format", "not_found", "expired", "consumed", "cancelled"]


async def resolve_payment_signing_link(
  session: AsyncSession, token: str, *, allow_consumed_within_ms: float = 0, now: datetime | None = None
) -> dict[str, Any] | SigningLinkRefusal:
  """resolvePaymentSigningLink: the link of a clear token from the public surface (the code is the only guard: strict hash
  equality, then cancellation, consumption and expiry), or why there is none. `allow_consumed_within_ms` lets the follow-up
  calls of the sitting that consumed the link keep answering. Never log the token."""
  if not is_valid_invite_token_format(token):
    return "invalid_format"
  row = (
    (await session.execute(text(f"SELECT {_LINK_COLUMNS} FROM payment_signing_links WHERE token_hash = :h"), {"h": hash_invite_token(token)}))
    .mappings()
    .one_or_none()
  )
  if row is None:
    return "not_found"
  at = now or datetime.now(UTC)
  if row["cancelled_at"] is not None:
    return "cancelled"
  if row["consumed_at"] is not None:
    if allow_consumed_within_ms > 0 and row["consumed_at"] + timedelta(milliseconds=allow_consumed_within_ms) > at:
      return pg_row(row)
    return "consumed"
  if row["expires_at"] <= at:
    return "expired"
  return pg_row(row)


async def _update_open_link(session: AsyncSession, link_id: str, column: Literal["batch_id", "consumed_at"], value: Any) -> None:
  await session.execute(
    text(f"UPDATE payment_signing_links SET {column} = :value WHERE id = :id AND consumed_at IS NULL AND cancelled_at IS NULL"),
    {"value": value, "id": UUID(str(link_id))},
  )


async def record_signing_link_batch(session: AsyncSession, link_id: str, batch_id: str) -> None:
  """recordSigningLinkBatch: the signing the link started at the bank (a restart may move the payments to a new one)."""
  await _update_open_link(session, link_id, "batch_id", UUID(str(batch_id)))


async def consume_payment_signing_link(session: AsyncSession, link_id: str, now: datetime | None = None) -> None:
  """consumePaymentSigningLink: the signing finalised: the link has done its work."""
  await _update_open_link(session, link_id, "consumed_at", now or datetime.now(UTC))


async def mark_signing_link_mailed(session: AsyncSession, link_id: UUID | str, now: datetime | None = None) -> None:
  await session.execute(
    text("UPDATE payment_signing_links SET mail_sent_at = :now WHERE id = :id"), {"now": now or datetime.now(UTC), "id": UUID(str(link_id))}
  )


async def cancel_payment_signing_link(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """cancelPaymentSigningLink over `{signingLinkId, now?}`: cancel an open link: owners, admins and the person who sent it.
  Cancelling twice answers the same; a consumed link cannot be cancelled (the signing happened). A BankID signing already
  running from the link is not stopped at the bank: the orders stay where the bank leaves them, as on Betalningar."""
  link = (
    (
      await ctx.session.execute(
        text("SELECT id, created_by, cancelled_at, consumed_at FROM payment_signing_links WHERE company_id = :c AND id = :id"),
        {"c": ctx.company_id, "id": UUID(str(input_["signingLinkId"]))},
      )
    )
    .mappings()
    .one_or_none()
  )
  if link is None:
    return OperationOutcome(ok=False, code="PAYMENT_SIGNING_LINK_NOT_FOUND")
  if link["created_by"] != ctx.user_id:
    role = await auth_service.get_company_role(ctx.session, ctx.user_id, company_id=ctx.company_id)
    if not role.ok or role.role not in COMPANY_ADMIN_ROLES:
      return OperationOutcome(ok=False, code="FORBIDDEN", message_sv="Bara den som skickade länken, företagets ägare eller en administratör kan avbryta den.")
  cancelled = OperationOutcome(ok=True, data={"signing_link_id": str(link["id"]), "cancelled": True})
  if link["cancelled_at"] is not None:
    return cancelled
  if link["consumed_at"] is not None:
    return OperationOutcome(ok=False, code="PAYMENT_SIGNING_LINK_NOT_OPEN")
  updated = await ctx.session.execute(
    text("""
      UPDATE payment_signing_links SET cancelled_at = :now
      WHERE id = :id AND company_id = :c AND consumed_at IS NULL AND cancelled_at IS NULL RETURNING id
    """),
    {"now": input_.get("now") or datetime.now(UTC), "id": link["id"], "c": ctx.company_id},
  )
  return cancelled if len(updated.all()) == 1 else OperationOutcome(ok=False, code="PAYMENT_SIGNING_LINK_NOT_OPEN")


async def list_open_payment_signing_links(ctx: OperationContext, now: datetime | None = None) -> list[dict[str, Any]]:
  """listOpenPaymentSigningLinks: the company's links still open (not consumed, cancelled or expired): what the Betalningar
  rows show."""
  rows = await ctx.session.execute(
    text("""
      SELECT id AS signing_link_id, recipient_email, order_ids AS payment_order_ids, expires_at, created_by, created_at,
             mail_sent_at IS NOT NULL AS email_sent
      FROM payment_signing_links
      WHERE company_id = :c AND consumed_at IS NULL AND cancelled_at IS NULL AND expires_at > :now
      ORDER BY created_at DESC LIMIT 200
    """),
    {"c": ctx.company_id, "now": now or datetime.now(UTC)},
  )
  return [pg_row(row) for row in rows.mappings()]


# ── The public page ──────────────────────────────────────────────────────────────────────────────────────────

type SigningLinkState = Literal["ready", "in_signing", "second_signature", "done", "changed"]
"""Where the basket of a link stands, for the page and the start route:
  ready:            every order approved, nothing at the bank: sign.
  in_signing:       the link started a signing and every order is still in it, unsigned: resume it (poll, or BankID again).
  second_signature: every order waits in the link's signing for another signatory: sign as that signatory.
  done:             the link's signing finalised (or every order moved past it).
  changed:          an order left 'approved' another way (cancelled, signed or un-approved elsewhere): nothing is signed
                    here."""

_WAITING_AT_BANK = frozenset({"submitted", "awaiting_signature"})
_PAST_SIGNING = frozenset({"awaiting_second_signer", "accepted", "executed", "rejected"})


def link_state(link: Mapping[str, Any], orders: Sequence[Mapping[str, Any]], batch: Mapping[str, Any] | None) -> SigningLinkState:
  if link["consumed_at"]:
    return "done"
  if len(orders) != len(set(link["order_ids"])):
    return "changed"
  statuses = {o["status"] for o in orders}
  if statuses <= {"approved"}:
    return "ready"
  in_link_batch = link["batch_id"] is not None and all(o["batch_id"] == link["batch_id"] for o in orders)
  if in_link_batch and batch and batch["status"] in ("created", "awaiting_signature") and statuses <= _WAITING_AT_BANK:
    return "in_signing"
  if in_link_batch and batch and batch["status"] == "awaiting_second_signer" and statuses <= {"awaiting_second_signer"}:
    return "second_signature"
  if in_link_batch and statuses <= _PAST_SIGNING:
    return "done"
  return "changed"


def _payee_label_of(order: Mapping[str, Any]) -> str:
  match order["payee_type"]:
    case "bankgiro":
      return format_payee_label({"type": "bankgiro", "bankgiro": order["payee_bankgiro"]}) if order["payee_bankgiro"] else ""
    case "plusgiro":
      return format_payee_label({"type": "plusgiro", "plusgiro": order["payee_plusgiro"]}) if order["payee_plusgiro"] else ""
    case "bank_account":
      return format_payee_label({"type": "bank_account", "clearing": order["payee_clearing"] or "", "account": order["payee_account"] or ""})
    case _:
      return order["payee_iban"] or ""


def _masked_iban(iban: str | None) -> str | None:
  compact = _WS.sub("", iban or "")
  if not compact:
    return None
  return "****" if len(compact) < 8 else f"{compact[:4]} **** {compact[-4:]}"


async def describe_sender(session: AsyncSession, link: Mapping[str, Any]) -> tuple[str, str]:
  """describeSender, `(company_name, requester)`: who asked, for the page and the mail: the byrå, else the sender by name,
  else the company."""
  described = await describe_invite(session, {"company_id": link["company_id"], "created_by": link["created_by"], "replace_connection_id": None})
  if described.requester != described.company_name:
    return described.company_name, described.requester
  full_name = (await session.execute(text("SELECT full_name FROM profiles WHERE id = :id"), {"id": UUID(str(link["created_by"]))})).scalar_one_or_none()
  return described.company_name, js_trim(full_name or "") or described.company_name


async def load_signing_link_basket(session: AsyncSession, link: Mapping[str, Any]) -> dict[str, Any]:
  """loadSigningLinkBasket, `{orders, batch, state}`: the orders of a link and the signing it started."""
  company_id = UUID(link["company_id"])
  orders = await _load_link_orders(session, company_id, link["order_ids"])
  batch: dict[str, Any] | None = None
  if link["batch_id"]:
    row = (
      (
        await session.execute(
          text("SELECT id, status FROM payment_order_batches WHERE id = :b AND company_id = :c"), {"b": UUID(link["batch_id"]), "c": company_id}
        )
      )
      .mappings()
      .one_or_none()
    )
    batch = pg_row(row) if row is not None else None
  return {"orders": orders, "batch": batch, "state": link_state(link, orders, batch)}


async def describe_payment_signing_link(session: AsyncSession, link: Mapping[str, Any]) -> dict[str, Any]:
  """describePaymentSigningLink: what the page shows: the basket, who asked, the account paying (its name and a masked
  IBAN, from the orders' debtor snapshot) and where the signing stands."""
  basket = await load_signing_link_basket(session, link)
  company_name, requester = await describe_sender(session, link)
  orders, batch = basket["orders"], basket["batch"]
  waiting = [o["id"] for o in orders if o["status"] == "awaiting_second_signer"] if batch and batch["status"] == "awaiting_second_signer" else []
  # Without the bank's recorded word the page names the online bank, as it did before.
  try:
    async with session.begin_nested():
      via_api = await order_second_signature.second_signature_via_api(session, UUID(link["company_id"]), waiting)
  except Exception:
    via_api = set()
  debtor = (orders[0]["debtor_snapshot"] if orders else None) or {}
  return {
    "state": basket["state"],
    "company_name": company_name,
    "requester": requester,
    "note": link["note"],
    "expires_at": link["expires_at"],
    "bank_name": debtor.get("bank_name"),
    "account": {"name": debtor.get("name"), "iban": _masked_iban(debtor.get("iban"))},
    "order_count": len(link["order_ids"]),
    "total_amount": Decimal(str(link["total_amount"])),
    "currency": link["currency"],
    "orders": [
      {
        "payment_order_id": o["id"],
        "payee_name": o["payee_name"],
        "payee_label": _payee_label_of(o),
        "amount": o["amount"],
        "currency": o["currency"],
        "requested_execution_date": o["requested_execution_date"],
        "reference_type": o["reference_type"],
        "reference": o["reference"],
        "status": o["status"],
      }
      for o in orders
    ],
    "signing": {"batch_id": batch["id"], "status": batch["status"]} if batch else None,
    # The bank waits for another signatory and takes that signature through the API, not in its online bank.
    "second_signature_here": order_second_signature.second_signature_here(waiting, via_api),
  }


async def signing_belongs_to_link(session: AsyncSession, link: Mapping[str, Any], batch_id: str) -> bool:
  """signingBelongsToLink: whether a signing (payment_order_batches.id) is this link's to poll or sign again: the one the
  link recorded, or one whose payments are all the link's (a restart moved them, and recording the new id failed). Anything
  else of the company is not reachable through the link."""
  if link["batch_id"] == batch_id:
    return True
  rows = await session.execute(
    text("SELECT id FROM payment_orders WHERE company_id = :c AND batch_id = :b"), {"c": UUID(link["company_id"]), "b": UUID(batch_id)}
  )
  ids = [str(order_id) for order_id in rows.scalars()]
  return len(ids) > 0 and set(ids) <= set(link["order_ids"])


_FINAL_BATCH_STATUSES = frozenset({"signed", "awaiting_second_signer", "rejected"})
"""The batch statuses after which the link has done its work: the BankID signing finalised."""


def signing_link_done(signing: Mapping[str, Any]) -> bool:
  """signingLinkDone: whether a poll's answer finished the link's work: its BankID finalised. A second signature that failed
  answers awaiting_second_signer with the bank's code, and the link stays open for another try."""
  return signing["status"] in _FINAL_BATCH_STATUSES and not signing["failure_code"]
