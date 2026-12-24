"""Port of src/extensions/general/enable-banking/lib/__tests__/consent-expiry-notification.test.ts (3 cases): the Enable
Banking wrapper of the consent expiry mail (api.open_banking.consent_expiry_notification). The core mail is a recorder, as
in the TS."""

from typing import Any, cast

import pytest
from api.open_banking.consent_expiry_notification import send_consent_expiry_notification
from api.settings import settings
from api.transactions import bank_consent_expiry_notification as core

pytestmark = pytest.mark.asyncio

SESSION = cast(Any, object())
CONNECTION = {"id": "conn-1", "user_id": "user-1", "company_id": "co-1", "bank_name": "SEB"}


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
  calls: list[tuple[Any, ...]] = []

  async def send(*args: Any) -> None:
    calls.append(args)

  monkeypatch.setattr(core, "send_consent_expiry_notification", send)
  return calls


class TestSendConsentExpiryNotification:
  async def test_passes_through_to_the_shared_mail_while_there_is_no_switch_campaign(self, sent: list[Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "OPENPAYMENTS_SWITCH_DEADLINE", "")
    await send_consent_expiry_notification(SESSION, CONNECTION, 3, False, "https://app.test")
    assert sent == [(SESSION, CONNECTION, 3, False, "https://app.test")]

  async def test_sends_nothing_once_the_switch_campaign_is_on_before_the_deadline_too(self, sent: list[Any], monkeypatch: pytest.MonkeyPatch) -> None:
    # A renewal there is refused.
    monkeypatch.setattr(settings, "OPENPAYMENTS_SWITCH_DEADLINE", "2099-01-01")
    await send_consent_expiry_notification(SESSION, CONNECTION, 3, False, "https://app.test")
    assert sent == []

  async def test_sends_nothing_once_the_enable_banking_feed_has_ended_the_consent_is_moot(self, sent: list[Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "OPENPAYMENTS_SWITCH_DEADLINE", "2026-01-01")
    await send_consent_expiry_notification(SESSION, CONNECTION, 0, True, "https://app.test")
    assert sent == []
