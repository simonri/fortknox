"""Port of src/lib/bank-feed/__tests__/door.test.ts (9): who may read their bank through Open Payments
(api.transactions.bank_feed_door). The switches are the settings; has_capability is spied on, as the TS mocked it, and the
door over the real grants is one case more."""

from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.companies import capabilities
from api.companies.entitlement_keys import CAPABILITY
from api.settings import settings
from api.tests.tenancy.test_capabilities import MINUTE, at, bare_company, grant
from api.transactions import bank_feed_connect
from api.transactions.bank_feed_door import bank_feed_pilot, bank_feed_pilot_admits, open_bank_feed_door, reaches_uncovered_banks, starting_grants_exclude_trial
from api.transactions.operation_context import OperationContext
from sqlalchemy.ext.asyncio import AsyncSession

COMPANY = UUID("11111111-1111-4111-8111-111111111111")
FAKE: Any = object()


def read(monkeypatch: pytest.MonkeyPatch, companies: str = "", trials: str = "", uncovered: str = "") -> None:
  monkeypatch.setattr(settings, "OPENPAYMENTS_READING_COMPANY_IDS", companies)
  monkeypatch.setattr(settings, "OPENPAYMENTS_READING_TRIALS", trials)
  monkeypatch.setattr(settings, "OPENPAYMENTS_UNCOVERED_PILOT_COMPANY_IDS", uncovered)


class Entitled:
  """has_capability as a mock: its answers in turn (the last one stays), every call."""

  def __init__(self) -> None:
    self.answers: list[bool] = [False]
    self.calls: list[tuple[UUID, str, bool]] = []

  async def __call__(self, _session: Any, company_id: UUID, key: str, *, exclude_trial: bool = False) -> bool:
    self.calls.append((company_id, key, exclude_trial))
    return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


@pytest.fixture(autouse=True)
def _installation(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(bank_feed_connect, "_override", FAKE)
  read(monkeypatch)


@pytest.fixture
def entitled(monkeypatch: pytest.MonkeyPatch) -> Entitled:
  spy = Entitled()
  monkeypatch.setattr(capabilities, "has_capability", spy)
  return spy


def ctx(company_id: UUID = COMPANY, session: Any = None) -> OperationContext:
  return OperationContext(session=session, company_id=company_id, user_id=uuid4(), log=structlog.get_logger("test"))


class TestBankFeedPilot:
  def test_is_off_when_unset_or_empty_everyone_on_a_plan_with_star_and_exactly_the_listed_companies_otherwise(self, monkeypatch: pytest.MonkeyPatch) -> None:
    assert bank_feed_pilot() is None
    read(monkeypatch, " , ")
    assert bank_feed_pilot() is None
    read(monkeypatch, "*")
    assert bank_feed_pilot() == "all"
    read(monkeypatch, "co-2, co-1 ,co-3")
    assert bank_feed_pilot() == {"co-2", "co-1", "co-3"}

  @pytest.mark.parametrize(("value", "excluded"), [("", True), ("false", True), ("1", True), (" true ", False)])
  def test_counts_the_seeded_trial_only_when_reading_trials_is_exactly_true(self, value: str, excluded: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    read(monkeypatch, trials=value)
    assert starting_grants_exclude_trial() is excluded

  @pytest.mark.parametrize(("companies", "answer"), [("", "no"), ("*", "with_capability"), (str(COMPANY), "yes"), ("other", "no")])
  def test_answers_the_cron_without_the_plan_check(self, companies: str, answer: str, monkeypatch: pytest.MonkeyPatch) -> None:
    read(monkeypatch, companies)
    assert bank_feed_pilot_admits(str(COMPANY)) == answer


@pytest.mark.asyncio
class TestOpenBankFeedDoor:
  async def test_is_closed_without_a_connector_key_whatever_the_switch_says(self, monkeypatch: pytest.MonkeyPatch, entitled: Entitled) -> None:
    monkeypatch.setattr(bank_feed_connect, "_override", None)
    read(monkeypatch, "*")
    assert await open_bank_feed_door(ctx()) == {"ok": False, "reason": "no_connector"}
    assert entitled.calls == []

  async def test_is_closed_when_the_switch_is_unset_enable_banking_stays_the_feed(self, entitled: Entitled) -> None:
    entitled.answers = [True]
    assert await open_bank_feed_door(ctx()) == {"ok": False, "reason": "not_in_pilot"}
    assert entitled.calls == []

  async def test_lets_exactly_the_listed_companies_in_whatever_their_plan(self, monkeypatch: pytest.MonkeyPatch, entitled: Entitled) -> None:
    read(monkeypatch, f"{COMPANY},other")
    assert await open_bank_feed_door(ctx()) == {"ok": True, "connect": FAKE}
    assert await open_bank_feed_door(ctx(uuid4())) == {"ok": False, "reason": "not_in_pilot"}
    assert entitled.calls == []

  async def test_with_star_asks_for_a_paid_grant_the_seeded_trial_does_not_open_it(self, monkeypatch: pytest.MonkeyPatch, entitled: Entitled) -> None:
    read(monkeypatch, "*")
    entitled.answers = [True, False]
    assert await open_bank_feed_door(ctx()) == {"ok": True, "connect": FAKE}
    assert await open_bank_feed_door(ctx()) == {"ok": False, "reason": "subscription"}
    assert entitled.calls == [(COMPANY, "bank_sync", True)] * 2

  async def test_with_star_and_reading_trials_lets_the_seeded_trial_in(self, monkeypatch: pytest.MonkeyPatch, entitled: Entitled) -> None:
    read(monkeypatch, "*", trials="true")
    entitled.answers = [True, False]
    assert await open_bank_feed_door(ctx()) == {"ok": True, "connect": FAKE}
    assert await open_bank_feed_door(ctx()) == {"ok": False, "reason": "subscription"}
    assert entitled.calls == [(COMPANY, "bank_sync", False)] * 2

  async def test_reads_the_companys_own_grants(self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> None:
    trial = await bare_company(session)
    await grant(session, CAPABILITY.bank_sync, company_id=trial, source="trial", expires_at=at(MINUTE))
    read(monkeypatch, "*")
    assert await open_bank_feed_door(ctx(trial, session)) == {"ok": False, "reason": "subscription"}
    read(monkeypatch, "*", trials="true")
    assert (await open_bank_feed_door(ctx(trial, session)))["ok"] is True


class TestReachesUncoveredBanks:
  def test_is_off_when_unset_or_empty_and_lets_exactly_the_listed_companies_through_to_a_held_back_bank(self, monkeypatch: pytest.MonkeyPatch) -> None:
    assert reaches_uncovered_banks(str(COMPANY)) is False
    read(monkeypatch, uncovered=" , ")
    assert reaches_uncovered_banks(str(COMPANY)) is False
    read(monkeypatch, uncovered=f"co-2, {COMPANY} ")
    assert reaches_uncovered_banks(str(COMPANY)) is True
    assert reaches_uncovered_banks("co-3") is False
    # Never a wildcard: the list is for proving a fix with one company, not opening a bank.
    read(monkeypatch, uncovered="*")
    assert reaches_uncovered_banks(str(COMPANY)) is False
