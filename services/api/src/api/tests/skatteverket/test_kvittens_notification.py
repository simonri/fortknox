"""Port of src/extensions/general/skatteverket/__tests__/kvittens-notification.test.ts: the mail is claimed in notification_log
before it is sent, so overlapping cron runs send one. The claims are real rows under the table's partial unique index."""

from dataclasses import replace
from typing import Any

import pytest
import pytest_asyncio
from api.mailer.service import SendEmailOptions, SendEmailResult
from api.notifications import service as notifications
from api.skatteverket.kvittens_notification import KvittensNotification, send_kvittens_notification
from api.tests.salary.conftest import refuse
from api.tests.skatteverket.world import World
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

REFERENCE = "3f9d3c9a-1c2b-4d5e-8f6a-7b8c9d0e1f2a"


@pytest_asyncio.fixture
async def kvittens(world: World) -> KvittensNotification:
  return KvittensNotification(await world.company("5560000000"), str(world.user.id), "agi", "202606", "KV-123", REFERENCE)


async def claims(world: World) -> list[dict[str, Any]]:
  result = await world.session.execute(
    text("SELECT user_id::text, company_id::text, notification_type, reference_id::text, delivery_status FROM notification_log")
  )
  return [dict(row) for row in result.mappings()]


async def claim(world: World, kvittens: KvittensNotification) -> None:
  """Another cron run's claim."""
  await world.session.execute(
    text("""
      INSERT INTO notification_log (user_id, company_id, notification_type, reference_id, days_before, delivery_status)
      VALUES (:u, :c, 'skv_kvittens', :r, 0, 'sent')
    """),
    {"u": kvittens.user_id, "c": kvittens.company_id, "r": kvittens.reference_id},
  )


async def test_claims_before_it_sends(world: World, kvittens: KvittensNotification, monkeypatch: pytest.MonkeyPatch) -> None:
  at_send_time: list[dict[str, Any]] = []

  async def send(_options: SendEmailOptions) -> SendEmailResult:
    at_send_time.extend(await claims(world))
    return SendEmailResult(success=True)

  monkeypatch.setattr(world.mail, "send_email", send)
  assert await send_kvittens_notification(world.session, kvittens) is None
  assert at_send_time == [
    {
      "user_id": kvittens.user_id,
      "company_id": kvittens.company_id,
      "notification_type": "skv_kvittens",
      "reference_id": REFERENCE,
      "delivery_status": "sent",
    }
  ]


async def test_a_claim_lost_to_an_overlapping_run_sends_nothing(world: World, kvittens: KvittensNotification, monkeypatch: pytest.MonkeyPatch) -> None:
  async def member_email(*_: Any) -> str:
    # The other run claims after this one looked.
    await claim(world, kvittens)
    return "user@example.com"

  monkeypatch.setattr(notifications, "resolve_member_email", member_email)
  assert await send_kvittens_notification(world.session, kvittens) == "duplicate"
  assert world.mail.sent == []
  assert len(await claims(world)) == 1


async def test_a_claim_that_fails_otherwise_sends_nothing(world: World, kvittens: KvittensNotification) -> None:
  await refuse(world.session, "notification_log", "BEFORE INSERT", "canceling statement", "57014")
  assert await send_kvittens_notification(world.session, kvittens) == "claim_failed"
  assert world.mail.sent == []


async def test_an_existing_claim_ends_it_before_the_recipient_is_looked_up(
  world: World, kvittens: KvittensNotification, monkeypatch: pytest.MonkeyPatch
) -> None:
  await claim(world, kvittens)

  async def unexpected(*_: Any) -> str:
    raise AssertionError("the recipient was looked up")

  monkeypatch.setattr(notifications, "resolve_member_email", unexpected)
  assert await send_kvittens_notification(world.session, kvittens) == "duplicate"
  assert world.mail.sent == []


@pytest.mark.parametrize(("error", "reason"), [("smtp down", "send_failed"), (RuntimeError("network"), "error")], ids=["refused", "raised"])
async def test_a_failed_send_releases_the_claim(world: World, kvittens: KvittensNotification, error: str | Exception, reason: str) -> None:
  world.mail.error = error
  assert await send_kvittens_notification(world.session, kvittens) == reason
  assert await claims(world) == []
  world.mail.error = None
  assert await send_kvittens_notification(world.session, kvittens) is None


async def test_a_composite_key_claims_the_same_uuid_every_run(world: World, kvittens: KvittensNotification) -> None:
  vat = replace(kvittens, kind="vat", reference_id=f"vat_{kvittens.company_id}_202606")
  assert await send_kvittens_notification(world.session, vat) is None
  [first] = await claims(world)
  assert await send_kvittens_notification(world.session, vat) == "duplicate"
  await world.session.execute(text("DELETE FROM notification_log"))
  assert await send_kvittens_notification(world.session, vat) is None
  assert await claims(world) == [first]


async def test_the_composite_keys_uuid_is_accounteds(world: World, kvittens: KvittensNotification) -> None:
  """SHA-256 of the key, cut as a uuid: `printf %s vat_company-1_202606 | sha256sum`."""
  await send_kvittens_notification(world.session, replace(kvittens, kind="vat", reference_id="vat_company-1_202606"))
  assert [row["reference_id"] for row in await claims(world)] == ["4da6259b-624b-ae5c-13b6-46bdeb35bd87"]


async def test_without_a_configured_mailer_nothing_is_claimed(world: World, kvittens: KvittensNotification, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(world.mail, "is_configured", lambda: False)
  assert await send_kvittens_notification(world.session, kvittens) == "email_not_configured"
  assert await claims(world) == []


async def test_a_token_owner_who_left_the_company_gets_no_mail(world: World, kvittens: KvittensNotification, monkeypatch: pytest.MonkeyPatch) -> None:
  async def nobody(*_: Any) -> None:
    return None

  monkeypatch.setattr(notifications, "resolve_member_email", nobody)
  assert await send_kvittens_notification(world.session, kvittens) == "no_recipient"
  assert world.mail.sent == []
  assert await claims(world) == []
