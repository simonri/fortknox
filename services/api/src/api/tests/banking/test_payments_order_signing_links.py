"""Port of src/lib/payments/orders/__tests__/signing-links.test.ts (30): who may send a payment signing link, which orders
it may cover, how its token resolves, where its basket stands and what the page shows. The links, orders and signings are
real rows; the mail, the brand's base URL and the payments door are faked as the TS mocked them."""

import re
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices.service import OperationOutcome
from api.mailer import brand_sender, send_payment_signing_request
from api.models.user import User
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.banking.conftest import insert_cash_account, set_role
from api.tests.banking.payment_order_seed import DEBTOR, insert_order, insert_signing
from api.tests.banking.payment_order_world import PaymentOrderWorld
from api.tests.fixtures.pg import insert_company_member, insert_user
from api.tests.tenancy.conftest import new_team
from api.transactions.bank_feed_invites import generate_invite_token, hash_invite_token
from api.transactions.operation_context import OperationContext
from api.transactions.payments import order_switched_on
from api.transactions.payments.order_signing_links import (
  cancel_payment_signing_link,
  consume_payment_signing_link,
  describe_payment_signing_link,
  issue_payment_signing_link,
  link_state,
  list_open_payment_signing_links,
  preview_payment_signing_link,
  resolve_payment_signing_link,
  signing_belongs_to_link,
  signing_link_done,
)
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

HOUR_MS = 60 * 60 * 1000


class World(PaymentOrderWorld):
  door: AsyncSpy
  mail: AsyncSpy

  async def order(self, day: int, status: str = "approved", *, account: UUID | None = None, columns: Mapping[str, Any] | None = None, **kwargs: Any) -> str:
    order_id = await insert_order(self.session, self.company, self.user, account or self.account, day=day, status=status, **kwargs)
    await self.change("payment_orders", UUID(order_id), columns or {})
    return order_id

  async def pair(self) -> list[str]:
    return [await self.order(1), await self.order(2)]

  async def signing(self, status: str) -> UUID:
    return await insert_signing(self.session, self.company, self.user, status)

  async def second_signature_pair(self, *via_api: bool) -> tuple[list[str], UUID]:
    batch = await self.signing("awaiting_second_signer")
    orders = [
      await self.order(day, "awaiting_second_signer", signing=batch, second_signature_via_api=api) for day, api in enumerate(via_api or (True, True), start=1)
    ]
    return orders, batch

  async def clear(self) -> None:
    await self.session.execute(text("DELETE FROM payment_signing_links"))

  async def link(self, orders: list[str], **columns: Any) -> tuple[str, str]:
    """linkRow: a stored link over `orders`, as (id, token)."""
    token, token_hash = generate_invite_token()
    values = {
      "id": uuid4(),
      "company_id": self.company,
      "created_by": self.user,
      "token_hash": token_hash,
      "recipient_email": "anna@example.se",
      "note": "Oktober",
      "order_ids": [UUID(i) for i in orders],
      "total_amount": 1475,
      "currency": "SEK",
      "expires_at": datetime.now(UTC) + timedelta(hours=72),
      **columns,
    }
    await self.session.execute(
      text(f"INSERT INTO payment_signing_links ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"),
      values,
    )
    return str(values["id"]), token

  async def resolved(self, orders: list[str], **columns: Any) -> dict[str, Any]:
    """The link as the page reads it."""
    _, token = await self.link(orders, **columns)
    link = await resolve_payment_signing_link(self.session, token, allow_consumed_within_ms=HOUR_MS)
    assert isinstance(link, dict)
    return link

  async def rows(self) -> list[dict[str, Any]]:
    return [dict(r) for r in (await self.session.execute(text("SELECT * FROM payment_signing_links ORDER BY created_at"))).mappings()]

  async def as_other(self, role: str) -> OperationContext:
    other = await insert_user(self.session)
    await insert_company_member(self.session, self.company, other, role)
    return replace(self.ctx, user_id=other)

  async def issue(self, orders: list[str], *, ctx: OperationContext | None = None, **input_: Any) -> OperationOutcome:
    return await issue_payment_signing_link(ctx or self.ctx, {"orderIds": orders, **input_})

  async def describe(self, orders: list[str], **columns: Any) -> dict[str, Any]:
    return await describe_payment_signing_link(self.session, await self.resolved(orders, **columns))


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  await session.execute(text("UPDATE companies SET name = 'Bolaget AB' WHERE id = :c"), {"c": company})
  await session.execute(text("UPDATE profiles SET full_name = 'Karin Byråsson' WHERE id = :u"), {"u": user.id})
  world = World(session, company, user, await insert_cash_account(session, company), monkeypatch)
  world.door = AsyncSpy({"ok": True, "provider": object()})
  world.mail = AsyncSpy(True)
  monkeypatch.setattr(order_switched_on, "open_payments_door", world.door)
  monkeypatch.setattr(send_payment_signing_request, "send_payment_signing_request_mail", world.mail)
  monkeypatch.setattr(brand_sender, "get_base_url_for_company", AsyncSpy("https://app.accounted.se"))
  return world


def supplier_payment() -> dict[str, Any]:
  """The columns that turn the seed's skattekonto order into a supplier payment."""
  return {"purpose": "supplier_invoice", "supplier_invoice_id": uuid4(), "payee_source": "supplier"}


def refusal(outcome: OperationOutcome) -> tuple[bool, str | None]:
  return outcome.ok, outcome.code


def picked(actual: Mapping[str, Any], expected: Mapping[str, Any]) -> dict[str, Any]:
  return {k: actual[k] for k in expected}


@pytest.mark.asyncio
class TestIssuePaymentSigningLink:
  async def test_stores_only_the_hash_covers_exactly_the_orders_mails_the_link_and_answers_the_url_once(self, world: World) -> None:
    o1, o2 = await world.pair()
    result = await world.issue([o1, o2, o1], recipientEmail=" Anna@Example.se ", note="  Oktober  ")
    assert result.ok and not result.dry_run
    [row] = await world.rows()
    expected = {"signing_link_id": str(row["id"]), "email_sent": True, "order_count": 2, "total_amount": Decimal(1475), "currency": "SEK"}
    assert picked(result.data, expected) == expected
    token = result.data["url"].split("/betala/")[1]
    assert result.data["url"] == f"https://app.accounted.se/betala/{token}"
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
    stored = {
      "company_id": world.company,
      "created_by": world.user,
      "token_hash": hash_invite_token(token),
      "recipient_email": "anna@example.se",
      "note": "Oktober",
      "order_ids": [UUID(o1), UUID(o2)],
      "total_amount": Decimal(1475),
      "currency": "SEK",
      "batch_id": None,
    }
    assert picked(row, stored) == stored
    assert token not in str(row)
    assert round((row["expires_at"] - datetime.now(UTC)).total_seconds() / 3600) == 72
    [(_, mailed)] = world.mail.calls
    sent = {
      "email": "anna@example.se",
      "url": result.data["url"],
      "order_count": 2,
      "total_amount": Decimal(1475),
      "company_name": "Bolaget AB",
      "requester": "Karin Byråsson",
      "note": "Oktober",
    }
    assert picked(mailed, sent) == sent
    assert row["mail_sent_at"] is not None

  async def test_answers_the_url_with_email_sent_false_when_nobody_is_named_or_the_mail_fails(self, world: World) -> None:
    orders = await world.pair()
    plain = await world.issue(orders)
    assert plain.ok and plain.data["email_sent"] is False
    assert world.mail.calls == []

    await world.clear()
    world.mail.answer = False
    failed = await world.issue(orders, recipientEmail="anna@example.se")
    assert failed.ok and failed.data["email_sent"] is False
    assert "/betala/" in failed.data["url"]
    assert [r["mail_sent_at"] for r in await world.rows()] == [None]

  async def test_covers_approved_orders_only(self, world: World) -> None:
    approved, submitted, draft = await world.order(1), await world.order(2, "submitted"), await world.order(3, "draft")
    result = await world.issue([approved, submitted])
    assert refusal(result) == (False, "PAYMENT_ORDERS_WRONG_STATUS")
    assert result.details == {"orders": [{"id": submitted, "status": "submitted"}]}
    assert refusal(await world.issue([approved, draft])) == (False, "PAYMENT_ORDERS_WRONG_STATUS")
    assert await world.rows() == []

  async def test_covers_one_account_in_one_currency(self, world: World) -> None:
    other = await insert_cash_account(world.session, world.company, ledger_account="1940")
    order = await world.order(1)
    assert refusal(await world.issue([order, await world.order(2, account=other)])) == (False, "PAYMENT_ORDERS_MIXED_ACCOUNTS")
    euro = await world.order(3, columns={"currency": "EUR", **supplier_payment()})
    assert refusal(await world.issue([order, euro])) == (False, "PAYMENT_ORDERS_MIXED_CURRENCY")
    assert await world.rows() == []

  async def test_answers_not_found_for_an_order_that_is_not_the_company_s(self, world: World) -> None:
    assert refusal(await world.issue([await world.order(1), str(uuid4())])) == (False, "PAYMENT_ORDER_NOT_FOUND")

  async def test_lets_owners_admins_and_the_person_who_prepared_every_order_send_it_nobody_else(self, world: World) -> None:
    orders = await world.pair()
    assert (await world.issue(orders, ctx=await world.as_other("admin"))).ok
    await world.clear()

    member = await world.as_other("member")
    refused = await world.issue(orders, ctx=member)
    assert refusal(refused) == (False, "FORBIDDEN")
    assert refused.message_sv == "Bara företagets ägare, en administratör eller den som förberedde betalningarna kan be någon annan signera dem."

    await set_role(world.session, world.company, world.user, "member")
    assert (await world.issue(orders)).ok  # the member prepared both
    await world.clear()

    theirs = await world.order(3, columns={"user_id": member.user_id})
    assert refusal(await world.issue([orders[0], theirs])) == (False, "FORBIDDEN")

    await set_role(world.session, world.company, world.user, "viewer")
    assert refusal(await world.issue(orders)) == (False, "FORBIDDEN")
    await world.session.execute(text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": world.company, "u": world.user})
    assert refusal(await world.issue(orders)) == (False, "FORBIDDEN")

  async def test_refuses_orders_another_open_link_already_covers(self, world: World) -> None:
    o1, o2 = await world.pair()
    link_id, _ = await world.link([o2])
    result = await world.issue([o1, o2])
    assert refusal(result) == (False, "PAYMENT_SIGNING_LINK_ALREADY_OPEN")
    assert result.details == {"signing_link_ids": [link_id]}
    assert len(await world.rows()) == 1
    assert (await world.issue([o1])).ok

  async def test_refuses_when_the_company_cannot_pay_through_the_bank_an_empty_selection_and_a_long_note(self, world: World) -> None:
    order = await world.order(1)
    world.door.answer = {"ok": False, "reason": "subscription"}
    result = await world.issue([order])
    assert (*refusal(result), result.details) == (False, "PAYMENTS_UNAVAILABLE", {"reason": "subscription"})
    world.door.answer = {"ok": True, "provider": object()}
    assert refusal(await world.issue([])) == (False, "PAYMENT_ORDERS_EMPTY_SELECTION")
    assert refusal(await world.issue([order], note="x" * 501)) == (False, "VALIDATION_ERROR")
    assert refusal(await world.issue([order], note="\U0001f600" * 251)) == (False, "VALIDATION_ERROR")  # UTF-16 units, as JS counts
    assert await world.rows() == []


@pytest.mark.asyncio
class TestIssueForTheSecondSignature:
  """SEB takes the second signature through the API."""

  async def test_covers_every_order_of_one_signing_the_bank_holds_for_another_signatory_and_names_that_signing(self, world: World) -> None:
    orders, batch = await world.second_signature_pair()
    preview = await preview_payment_signing_link(world.ctx, {"orderIds": orders})
    assert preview.ok and preview.preview["second_signature"] is True

    result = await world.issue(orders, recipientEmail="anna@example.se")
    assert result.ok and result.data["order_count"] == 2
    [row] = await world.rows()
    assert (str(row["id"]), [str(i) for i in row["order_ids"]], row["batch_id"]) == (result.data["signing_link_id"], orders, batch)

  async def test_refuses_a_bank_that_takes_the_second_signature_in_its_online_bank(self, world: World) -> None:
    orders, _ = await world.second_signature_pair(False, False)
    assert refusal(await world.issue(orders)) == (False, "PAYMENT_SECOND_SIGNATURE_IN_ONLINE_BANK")
    assert await world.rows() == []

  async def test_names_every_payment_of_the_signing_that_waits(self, world: World) -> None:
    (o1, o2), _ = await world.second_signature_pair()
    result = await world.issue([o1])
    assert refusal(result) == (False, "PAYMENT_ORDERS_WRONG_STATUS")
    assert result.details == {"reason": "second_signature_names_every_payment", "missing": [o2]}
    assert await world.rows() == []

  async def test_refuses_a_basket_where_the_bank_did_not_say_the_api_for_every_payment(self, world: World) -> None:
    orders, _ = await world.second_signature_pair(True, False)
    assert refusal(await world.issue(orders)) == (False, "PAYMENT_SECOND_SIGNATURE_IN_ONLINE_BANK")
    assert await world.rows() == []

  async def test_refuses_orders_from_two_signings_or_not_all_waiting_for_the_other_signatory(self, world: World) -> None:
    batch = await world.signing("awaiting_second_signer")
    o1 = await world.order(1, "awaiting_second_signer", signing=batch, second_signature_via_api=True)
    elsewhere = await world.order(2, "awaiting_second_signer", signing=await world.signing("awaiting_second_signer"), second_signature_via_api=True)
    accepted = await world.order(3, "accepted", signing=batch)
    for other in (elsewhere, accepted):
      assert refusal(await world.issue([o1, other])) == (False, "PAYMENT_ORDERS_WRONG_STATUS")
    assert await world.rows() == []


@pytest.mark.asyncio
class TestPreviewPaymentSigningLink:
  async def test_runs_every_rule_and_mints_nothing_no_row_no_mail_no_url(self, world: World) -> None:
    orders = await world.pair()
    result = await preview_payment_signing_link(world.ctx, {"orderIds": orders, "recipientEmail": "anna@example.se"})
    assert result.ok and result.dry_run
    assert result.preview == {
      "payment_order_ids": orders,
      "order_count": 2,
      "total_amount": Decimal(1475),
      "currency": "SEK",
      "payees": ["Skatteverket", "Skatteverket"],
      "second_signature": False,
      "recipient_email": "anna@example.se",
      "email_will_be_sent": True,
      "note": None,
      "valid_hours": 72,
      "url": None,
    }
    assert await world.rows() == []
    assert world.mail.calls == []
    cancelled = await world.order(3, "cancelled")
    assert refusal(await preview_payment_signing_link(world.ctx, {"orderIds": [cancelled, orders[1]]})) == (False, "PAYMENT_ORDERS_WRONG_STATUS")


@pytest.mark.asyncio
class TestResolvePaymentSigningLink:
  async def test_refuses_a_malformed_token_without_reading_and_looks_a_token_up_by_its_hash(self, world: World) -> None:
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
      statements.append(statement)

    engine = world.session.get_bind().engine
    event.listen(engine, "before_cursor_execute", record)
    try:
      assert await resolve_payment_signing_link(world.session, "short") == "invalid_format"
      assert statements == []
      assert await resolve_payment_signing_link(world.session, "A" * 43) == "not_found"
      assert len(statements) == 1
    finally:
      event.remove(engine, "before_cursor_execute", record)
    link_id, token = await world.link(await world.pair())
    link = await resolve_payment_signing_link(world.session, token)
    assert isinstance(link, dict)
    assert link["id"] == link_id
    assert "token_hash" not in link

  async def test_refuses_an_expired_and_a_cancelled_link(self, world: World) -> None:
    orders = await world.pair()
    past = datetime.now(UTC) - timedelta(seconds=1)
    _, expired = await world.link(orders, created_at=past - timedelta(hours=72), expires_at=past)
    assert await resolve_payment_signing_link(world.session, expired) == "expired"
    _, cancelled = await world.link(orders, cancelled_at=datetime.now(UTC))
    assert await resolve_payment_signing_link(world.session, cancelled, allow_consumed_within_ms=HOUR_MS) == "cancelled"

  async def test_answers_a_consumed_link_only_within_the_grace_window_asked_for(self, world: World) -> None:
    orders = await world.pair()
    _, token = await world.link(orders, consumed_at=datetime.now(UTC) - timedelta(minutes=1))
    assert await resolve_payment_signing_link(world.session, token) == "consumed"
    assert isinstance(await resolve_payment_signing_link(world.session, token, allow_consumed_within_ms=HOUR_MS), dict)
    _, token = await world.link(orders, consumed_at=datetime.now(UTC) - timedelta(hours=2))
    assert await resolve_payment_signing_link(world.session, token, allow_consumed_within_ms=HOUR_MS) == "consumed"


class TestLinkState:
  LINK = {"order_ids": ["o1", "o2"], "batch_id": None, "consumed_at": None}

  @staticmethod
  def orders(*statuses: str, batch: str | None = None) -> list[dict[str, Any]]:
    return [{"id": f"o{n}", "status": status, "batch_id": batch} for n, status in enumerate(statuses, start=1)]

  def test_is_ready_while_every_order_is_approved(self) -> None:
    assert link_state(self.LINK, self.orders("approved", "approved"), None) == "ready"

  def test_is_changed_when_an_order_was_cancelled_un_approved_signed_elsewhere_or_is_gone(self) -> None:
    assert link_state(self.LINK, self.orders("approved", "cancelled"), None) == "changed"
    assert link_state(self.LINK, self.orders("approved", "draft"), None) == "changed"
    assert link_state(self.LINK, self.orders("awaiting_signature", "awaiting_signature", batch="b-dashboard"), None) == "changed"
    assert link_state({**self.LINK, "batch_id": "b-link"}, self.orders("accepted", "accepted", batch="b-dashboard"), None) == "changed"
    assert link_state(self.LINK, self.orders("approved"), None) == "changed"

  def test_is_in_signing_while_the_link_s_own_signing_holds_every_order_unsigned_and_done_once_it_is_past(self) -> None:
    own = {**self.LINK, "batch_id": "b-link"}
    waiting = self.orders("submitted", "submitted", batch="b-link")
    assert link_state(own, waiting, {"id": "b-link", "status": "created"}) == "in_signing"
    assert link_state(own, waiting, {"id": "b-link", "status": "awaiting_signature"}) == "in_signing"
    assert link_state(own, waiting, {"id": "b-link", "status": "failed"}) == "changed"
    assert link_state(own, self.orders("accepted", "executed", batch="b-link"), None) == "done"
    assert link_state({**own, "consumed_at": "2026-10-14T09:00:00Z"}, waiting, None) == "done"

  def test_is_second_signature_while_its_signing_holds_every_order_for_another_signatory_and_done_once_given(self) -> None:
    own = {**self.LINK, "batch_id": "b-seb"}
    second = self.orders("awaiting_second_signer", "awaiting_second_signer", batch="b-seb")
    batch = {"id": "b-seb", "status": "awaiting_second_signer"}
    assert link_state(own, second, batch) == "second_signature"
    assert link_state({**own, "consumed_at": "2026-10-14T09:00:00Z"}, second, batch) == "done"
    assert link_state(own, self.orders("accepted", "accepted", batch="b-seb"), {"id": "b-seb", "status": "signed"}) == "done"


class TestSigningLinkDone:
  def test_is_the_end_of_a_finalised_bankid_never_of_a_second_signature_that_failed(self) -> None:
    assert signing_link_done({"status": "signed", "failure_code": None}) is True
    assert signing_link_done({"status": "awaiting_second_signer", "failure_code": None}) is True
    assert signing_link_done({"status": "awaiting_second_signer", "failure_code": "USER_CANCEL"}) is False
    assert signing_link_done({"status": "awaiting_signature", "failure_code": None}) is False


@pytest.mark.asyncio
class TestSigningBelongsToLink:
  async def test_admits_the_link_s_own_signing_or_one_holding_only_the_link_s_orders_never_another(self, world: World) -> None:
    own, moved, mixed = [await world.signing("awaiting_signature") for _ in range(3)]
    orders = [await world.order(day, "awaiting_signature", signing=moved) for day in (1, 2)]
    shared = await world.order(3, "awaiting_signature", signing=mixed)
    await world.order(4, "awaiting_signature", signing=mixed)
    link = await world.resolved([*orders, shared], batch_id=own)
    assert await signing_belongs_to_link(world.session, link, str(own)) is True
    assert await signing_belongs_to_link(world.session, link, str(moved)) is True
    assert await signing_belongs_to_link(world.session, link, str(mixed)) is False
    assert await signing_belongs_to_link(world.session, link, str(uuid4())) is False


@pytest.mark.asyncio
class TestCancelPaymentSigningLink:
  async def test_lets_the_sender_cancel_an_open_link_and_answers_the_same_twice(self, world: World) -> None:
    await set_role(world.session, world.company, world.user, "member")
    link_id, _ = await world.link(await world.pair())
    cancelled = await cancel_payment_signing_link(world.ctx, {"signingLinkId": link_id})
    assert (cancelled.ok, cancelled.data) == (True, {"signing_link_id": link_id, "cancelled": True})
    [first] = await world.rows()
    assert first["cancelled_at"] is not None
    again = await cancel_payment_signing_link(world.ctx, {"signingLinkId": link_id})
    assert (again.ok, again.data) == (True, cancelled.data)
    assert await world.rows() == [first]

  async def test_refuses_a_member_who_did_not_send_it_an_unknown_link_and_a_consumed_one(self, world: World) -> None:
    orders = await world.pair()
    link_id, _ = await world.link(orders)
    refused = await cancel_payment_signing_link(await world.as_other("member"), {"signingLinkId": link_id})
    assert refusal(refused) == (False, "FORBIDDEN")
    assert refused.message_sv == "Bara den som skickade länken, företagets ägare eller en administratör kan avbryta den."
    assert refusal(await cancel_payment_signing_link(world.ctx, {"signingLinkId": str(uuid4())})) == (False, "PAYMENT_SIGNING_LINK_NOT_FOUND")
    consumed, _ = await world.link(orders, consumed_at=datetime.now(UTC))
    assert refusal(await cancel_payment_signing_link(world.ctx, {"signingLinkId": consumed})) == (False, "PAYMENT_SIGNING_LINK_NOT_OPEN")
    assert [r["cancelled_at"] for r in await world.rows()] == [None, None]


@pytest.mark.asyncio
class TestListAndConsume:
  async def test_lists_the_open_links_without_their_token_and_consumes_a_link_once(self, world: World) -> None:
    orders = await world.pair()
    link_id, _ = await world.link(orders, mail_sent_at=datetime.now(UTC))
    cancelled, _ = await world.link(orders, cancelled_at=datetime.now(UTC))
    [link] = await list_open_payment_signing_links(world.ctx)
    expected = {"signing_link_id": link_id, "recipient_email": "anna@example.se", "payment_order_ids": orders, "email_sent": True}
    assert picked(link, expected) == expected
    assert set(link) == {*expected, "expires_at", "created_by", "created_at"}

    at = datetime.now(UTC)
    await consume_payment_signing_link(world.session, link_id, at)
    await consume_payment_signing_link(world.session, link_id, at + timedelta(hours=1))
    await consume_payment_signing_link(world.session, cancelled)
    assert {str(r["id"]): r["consumed_at"] for r in await world.rows()} == {link_id: at, cancelled: None}
    assert await list_open_payment_signing_links(world.ctx) == []


@pytest.mark.asyncio
class TestDescribePaymentSigningLink:
  async def test_answers_the_basket_the_page_shows(self, world: World) -> None:
    """Who asked, each payment, the account paying (masked), the total and the state."""
    o1 = await world.order(1, columns={"payee_name": "Derome Bygg AB", "reference": "4400112233"})
    o2 = await world.order(
      2,
      columns={
        **supplier_payment(),
        "payee_type": "bank_account",
        "payee_bankgiro": None,
        "payee_clearing": "3300",
        "payee_account": "1234567",
        "reference_type": "message",
        "reference": "F-1001",
      },
    )
    team = await new_team(world.session, world.user, kind="byra", name="Byrån AB")
    await world.change("companies", world.company, {"team_id": team})
    page = await world.describe([o1, o2])
    expected = {
      "state": "ready",
      "company_name": "Bolaget AB",
      "requester": "Byrån AB",
      "note": "Oktober",
      "bank_name": "SEB",
      "account": {"name": "Företagskonto", "iban": "SE35 **** 0003"},
      "order_count": 2,
      "total_amount": Decimal(1475),
      "currency": "SEK",
      "signing": None,
    }
    assert picked(page, expected) == expected
    first = {
      "payment_order_id": o1,
      "payee_name": "Derome Bygg AB",
      "payee_label": "BG 5050-1055",
      "amount": Decimal("737.5"),
      "reference_type": "ocr",
      "reference": "4400112233",
      "status": "approved",
    }
    second = {"payment_order_id": o2, "payee_label": "3300 1234567", "reference_type": "message", "reference": "F-1001"}
    assert [picked(order, fields) for order, fields in zip(page["orders"], (first, second), strict=True)] == [first, second]
    assert DEBTOR["iban"] not in str(page)

  async def test_names_the_sender_by_name_without_a_byra_and_reads_the_link_s_signing(self, world: World) -> None:
    batch = await world.signing("created")
    page = await world.describe([await world.order(day, "submitted", signing=batch) for day in (1, 2)], batch_id=batch)
    expected = {
      "requester": "Karin Byråsson",
      "state": "in_signing",
      "signing": {"batch_id": str(batch), "status": "created"},
      "second_signature_here": False,
    }
    assert picked(page, expected) == expected

  async def test_says_when_the_bank_waits_for_another_signatory_who_signs_on_a_page_from_its_message(self, world: World) -> None:
    orders, batch = await world.second_signature_pair()
    page = await world.describe(orders, batch_id=batch)
    expected = {
      "state": "second_signature",
      "signing": {"batch_id": str(batch), "status": "awaiting_second_signer"},
      "second_signature_here": True,
    }
    assert picked(page, expected) == expected

  async def test_names_the_sender_not_their_personal_team_when_the_company_sits_in_a_personal_team(self, world: World) -> None:
    team = await new_team(world.session, world.user, kind="personal", name="Personal")
    await world.change("companies", world.company, {"team_id": team})
    assert (await world.describe([await world.order(1)]))["requester"] == "Karin Byråsson"
