"""Port of src/lib/digital-mailboxes/__tests__/rollout.test.ts: the rollout and the doors it opens. The registry is faked until
channels.api.06 ports it; the cases of connecting outside the rollout come with connect.ts."""

import pytest
from api.notifications.digital_mailboxes import providers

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
