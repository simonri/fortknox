"""Port of src/lib/digital-mailboxes/__tests__/rollout.test.ts: the rollout and the doors it opens. The registry is faked until
channels.api.06 ports it."""

from typing import Any
from uuid import uuid4

import pytest
from api.notifications.digital_mailboxes import connect, providers

CLOSED = {"receive": False, "send": False}
OPEN = {"receive": True, "send": True}


@pytest.fixture(autouse=True)
def configured(monkeypatch: pytest.MonkeyPatch) -> None:
  provider = {"receiver": object(), "sender": object()}
  monkeypatch.setattr(providers, "get_digital_mailbox_providers", lambda: {"kivra": provider, "billo": provider})
  monkeypatch.setattr(providers.settings, "DIGITAL_MAILBOX_COMPANY_IDS", "")


def roll_out(monkeypatch: pytest.MonkeyPatch, companies: str) -> None:
  monkeypatch.setattr(providers.settings, "DIGITAL_MAILBOX_COMPANY_IDS", companies)


def test_the_rollout_is_nobody_when_empty_everyone_for_a_star_else_the_listed_companies(monkeypatch: pytest.MonkeyPatch) -> None:
  assert providers.digital_mailbox_rollout() == []
  roll_out(monkeypatch, "*")
  assert providers.digital_mailbox_rollout() == "all"
  assert providers.is_digital_mailbox_enabled("company-a") is True
  roll_out(monkeypatch, " company-a, company-b ,company-a,")
  assert providers.digital_mailbox_rollout() == ["company-a", "company-b"]


def test_lets_in_only_listed_companies_and_nobody_without_a_company(monkeypatch: pytest.MonkeyPatch) -> None:
  roll_out(monkeypatch, "company-a")
  assert providers.is_digital_mailbox_enabled("company-a") is True
  assert providers.is_digital_mailbox_enabled("company-b") is False
  assert providers.is_digital_mailbox_enabled(None) is False


def test_offers_the_configured_doors_to_a_company_in_the_rollout_and_none_to_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
  roll_out(monkeypatch, "company-a")
  assert providers.digital_mailbox_availability("company-a") == {"kivra": OPEN, "billo": OPEN}
  assert providers.digital_mailbox_availability("company-b") == {"kivra": CLOSED, "billo": CLOSED}


def test_offers_nothing_while_the_rollout_is_unset_credentials_or_not() -> None:
  assert providers.digital_mailbox_availability("company-a") == {"kivra": CLOSED, "billo": CLOSED}


class Untouchable:
  """A session that fails the test if the flow reaches the database."""

  def __getattr__(self, name: str) -> Any:
    raise AssertionError("the database must not be read for a company outside the rollout")


NOT_CONFIGURED = {"ok": False, "code": "DIGITAL_MAILBOX_NOT_CONFIGURED"}


@pytest.mark.asyncio
class TestConnectingOutsideTheRollout:
  @pytest.fixture(autouse=True)
  def another_company_is_in(self, monkeypatch: pytest.MonkeyPatch) -> None:
    roll_out(monkeypatch, str(uuid4()))

  async def test_refuses_to_connect_a_kivra_or_billo_mailbox_before_reading_anything(self) -> None:
    session: Any = Untouchable()
    asked: dict[str, Any] = {"company_id": uuid4(), "user_id": uuid4(), "log": None}
    assert await connect.connect_kivra_receive(session, **asked) == NOT_CONFIGURED
    representative = {"email": "test@example.test", "phone": "+46701740605"}
    assert await connect.connect_billo_receive(session, representative=representative, **asked) == NOT_CONFIGURED

  async def test_refuses_to_start_sending(self) -> None:
    session: Any = Untouchable()
    log: Any = None
    assert await connect.activate_sending(session, company_id=uuid4(), user_id=uuid4(), provider="billo", log=log) == NOT_CONFIGURED
