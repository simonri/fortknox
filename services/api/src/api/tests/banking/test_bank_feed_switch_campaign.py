"""Port of src/lib/bank-feed/__tests__/switch-campaign.test.ts (32 cases) and of the bank_switch_progress half of
tests/pg/bank-switch-campaign.pg.test.ts. The rows are real; the door's plan check and the connector are replaced as in the
TS. An `env` argument is the settings here."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from api.common.errors import get_structured_error
from api.common.js_error import error_with
from api.companies import capabilities
from api.models.user import User
from api.settings import settings
from api.tests.banking.switch_campaign_world import eb, insert_companies, insert_connections, op
from api.tests.banking.test_open_banking_sync import uid
from api.transactions import bank_feed_connect
from api.transactions import bank_feed_switch_campaign as campaign
from api.transactions.bank_feed_coverage import UNCOVERED_BANK_NEEDLES, bank_covered_by_open_payments
from api.transactions.bank_feed_switch_link import switch_deep_link, switch_link_for
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 10, 12, 10, tzinfo=UTC)
DEADLINE = "2026-11-09"
OFF = {"on": False, "deadline": None}


def at(iso: str) -> datetime:
  return datetime.fromisoformat(iso)


class Door:
  """has-capability and the connector, as the TS mocked them."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.monkeypatch = monkeypatch
    self.has = True
    self.entitled: set[str] = set()
    self.batches: list[tuple[list[str], str, bool]] = []
    self.connector(object())
    monkeypatch.setattr(capabilities, "has_capability", self._has)
    monkeypatch.setattr(capabilities, "get_company_ids_with_capability", self._batch)

  def connector(self, connect: Any) -> None:
    self.monkeypatch.setattr(bank_feed_connect, "get_bank_feed_connect", lambda: connect)

  def env(self, **values: str) -> None:
    for name, value in values.items():
      self.monkeypatch.setattr(settings, f"OPENPAYMENTS_{name}", value)

  async def _has(self, *_: Any, **__: Any) -> bool:
    return self.has

  async def _batch(self, _session: Any, ids: list[str], key: str, *, exclude_trial: bool = False) -> set[str]:
    self.batches.append((ids, key, exclude_trial))
    return self.entitled


@pytest.fixture
def door(monkeypatch: pytest.MonkeyPatch) -> Door:
  door = Door(monkeypatch)
  door.env(SWITCH_DEADLINE="", SWITCH_MAILS="", READING_COMPANY_IDS="", READING_TRIALS="")
  return door


@pytest.fixture
def statements(session: AsyncSession) -> Any:
  sent: list[str] = []

  def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
    sent.append(statement)

  engine = session.get_bind().engine
  event.listen(engine, "before_cursor_execute", record)
  yield sent
  event.remove(engine, "before_cursor_execute", record)


class TestSwitchCampaign:
  @pytest.mark.parametrize("raw", ["", "9 november", "2026-13-40", "2026-02-30"])
  def test_is_off_without_a_deadline_and_off_on_a_malformed_or_impossible_one(self, door: Door, raw: str) -> None:
    door.env(SWITCH_DEADLINE=raw)
    assert campaign.switch_campaign() == OFF

  def test_is_on_with_the_iso_date_trimmed(self, door: Door) -> None:
    door.env(SWITCH_DEADLINE=" 2026-11-09 ")
    assert campaign.switch_campaign() == {"on": True, "deadline": "2026-11-09"}

  @pytest.mark.parametrize(("raw", "enabled"), [("", False), ("1", False), ("TRUE", True)])
  def test_mails_are_a_separate_flag_exactly_true(self, door: Door, raw: str, enabled: bool) -> None:
    door.env(SWITCH_MAILS=raw)
    assert campaign.switch_mails_enabled() is enabled


def test_days_left_counts_whole_swedish_calendar_days_0_on_the_day_negative_after() -> None:
  assert campaign.switch_days_left(DEADLINE, NOW) == 28
  assert campaign.switch_days_left("2026-10-12", NOW) == 0
  assert campaign.switch_days_left("2026-10-11", NOW) == -1
  # 23:30 UTC on the 11th is already the 12th in Stockholm.
  assert campaign.switch_days_left("2026-10-12", at("2026-10-11T23:30:00Z")) == 0


class TestEnableBankingSunset:
  @pytest.mark.parametrize("raw", ["", "soon"])
  def test_is_off_while_the_campaign_is_off_whatever_the_date(self, door: Door, raw: str) -> None:
    door.env(SWITCH_DEADLINE=raw)
    assert campaign.enable_banking_sunset(at("2030-01-01T12:00:00Z")) is False

  def test_stays_off_before_and_on_the_deadline_day_and_is_on_from_the_swedish_day_after(self, door: Door) -> None:
    door.env(SWITCH_DEADLINE=DEADLINE)
    # 23:30Z on the 9th is already the 10th in Stockholm (UTC+1 in November).
    for moment, over in [
      (NOW, False),
      (at("2026-11-09T12:00:00Z"), False),
      (at("2026-11-09T22:30:00Z"), False),
      (at("2026-11-09T23:30:00Z"), True),
      (at("2026-11-10T07:00:00Z"), True),
      (at("2027-03-01T07:00:00Z"), True),
    ]:
      assert campaign.enable_banking_sunset(moment) is over

  def test_reads_the_environment_on_every_call(self, door: Door) -> None:
    door.env(SWITCH_DEADLINE="2026-01-01")
    assert campaign.enable_banking_sunset(NOW) is True
    door.env(SWITCH_DEADLINE="2099-01-01")
    assert campaign.enable_banking_sunset(NOW) is False

  def test_refuses_with_the_same_sentence_the_error_registry_carries(self) -> None:
    entry = get_structured_error(error_with("x", code="ENABLE_BANKING_SUNSET"))
    assert (entry.code, entry.message_sv, entry.retryable) == ("ENABLE_BANKING_SUNSET", campaign.ENABLE_BANKING_SUNSET_MESSAGE, False)


class TestEnableBankingClosedToNew:
  @pytest.mark.parametrize(("raw", "closed"), [("", False), ("soon", False), ("2099-01-01", True), ("2026-01-01", True)])
  def test_closes_from_the_moment_the_campaign_is_on_and_never_while_it_is_off(self, door: Door, raw: str, closed: bool) -> None:
    door.env(SWITCH_DEADLINE=raw)
    assert campaign.enable_banking_closed_to_new() is closed

  def test_says_where_the_bank_goes_instead(self) -> None:
    closed = "Den gamla bankkopplingen tar inte emot nya kopplingar."
    seb = "Koppla SEB med BankID under Kopplingar i stället, så hämtas transaktionerna genom den nya leverantören."
    wise = "Wise nås inte av den nya leverantören: importera kontoutdrag därifrån som fil under Importera, Bankfil."
    assert campaign.enable_banking_closed_message("SEB") == f"{closed} {seb}"
    assert campaign.enable_banking_closed_message("Wise") == f"{closed} {wise}"
    assert campaign.enable_banking_closed_message(None).startswith(f"{closed} Koppla banken med BankID under Kopplingar")

  def test_refuses_with_the_sentence_the_error_registry_carries(self) -> None:
    entry = get_structured_error(error_with("x", code="ENABLE_BANKING_CLOSED"))
    assert (entry.code, entry.message_sv) == ("ENABLE_BANKING_CLOSED", campaign.ENABLE_BANKING_CLOSED_MESSAGE)
    for bank in ("SEB", "Wise", None):
      assert campaign.enable_banking_closed_message(bank).startswith(campaign.ENABLE_BANKING_CLOSED_MESSAGE)


def test_names_the_banks_open_payments_does_not_reach_and_treats_every_other_bank_as_covered() -> None:
  for name in ("Wise", "PayPal", "Bank Norwegian", "Nordea First Card", "Juni", "JUNI Technology", "Wamo", "Pleo"):
    assert bank_covered_by_open_payments(name) is False
  # Svea Bank is served under SVEASESS although the provider's catalogue leaves it out.
  for name in ("Swedbank", "Nordea", "Länsförsäkringar Bank", "Lunar", "Revolut", "Svea Bank", None, ""):
    assert bank_covered_by_open_payments(name) is True
  assert UNCOVERED_BANK_NEEDLES == ("wise", "paypal", "norwegian", "first card", "juni", "wamo", "pleo")


def listed(name: str, bank: str) -> dict[str, str]:
  return {"connection_id": uid(name), "bank_name": bank}


class TestSwitchStateFrom:
  def test_is_done_with_no_enable_banking_row_left_counting_the_live_open_payments_connections(self) -> None:
    rows = [op("o1", "Swedbank"), op("o2", "SEB", status="pending_selection"), op("o3", "Nordea", status="pending")]
    assert campaign.switch_state_from(rows, DEADLINE, NOW) == {
      "state": "done",
      "pending": [],
      "uncovered": [],
      "open_payments": 2,
      "deadline": DEADLINE,
      "days_left": 28,
      "passed": False,
      "urgent": False,
    }

  def test_lists_the_active_enable_banking_rows_at_reachable_banks_without_a_sibling_as_pending(self) -> None:
    state = campaign.switch_state_from([eb("e1", "Swedbank"), eb("e2", "SEB")], DEADLINE, NOW)
    assert (state["state"], state["pending"]) == ("pending", [listed("e1", "Swedbank"), listed("e2", "SEB")])

  def test_drops_an_enable_banking_row_whose_bank_has_a_live_open_payments_sibling_matched_by_name(self) -> None:
    rows = [
      eb("e1", "Swedbank"),
      eb("e2", "Länsförsäkringar Bank"),
      eb("e3", "SEB"),
      op("o1", "Swedbank"),
      op("o2", "Länsförsäkringar", status="expired"),
    ]
    state = campaign.switch_state_from(rows, DEADLINE, NOW)
    assert (state["pending"], state["open_payments"]) == ([listed("e3", "SEB")], 2)

  def test_ignores_superseded_revoked_expired_and_errored_enable_banking_rows(self) -> None:
    rows = [
      eb("e1", "Swedbank", status="revoked", superseded_by=uid("o1")),
      eb("e2", "SEB", status="expired"),
      eb("e3", "Nordea", status="error"),
      eb("e4", "Handelsbanken", superseded_by=uid("o9")),
    ]
    state = campaign.switch_state_from(rows, DEADLINE, NOW)
    assert (state["state"], state["pending"], state["uncovered"]) == ("done", [], [])

  def test_treats_a_row_without_an_aggregator_as_enable_banking(self) -> None:
    assert campaign.switch_state_from([eb("e1", "Swedbank", aggregator=None)], DEADLINE, NOW)["pending"] == [listed("e1", "Swedbank")]

  def test_puts_the_banks_open_payments_does_not_reach_under_uncovered_before_any_name_match_could_claim_them(self) -> None:
    state = campaign.switch_state_from([eb("e1", "Nordea First Card"), eb("e2", "Wise"), op("o1", "Nordea")], DEADLINE, NOW)
    assert (state["state"], state["pending"]) == ("uncovered", [])
    assert state["uncovered"] == [listed("e1", "Nordea First Card"), listed("e2", "Wise")]

  def test_is_pending_when_both_kinds_are_present_with_both_lists_filled(self) -> None:
    state = campaign.switch_state_from([eb("e1", "Swedbank"), eb("e2", "PayPal")], DEADLINE, NOW)
    assert (state["state"], len(state["pending"]), len(state["uncovered"])) == ("pending", 1, 1)

  @pytest.mark.parametrize(
    ("deadline", "days_left", "urgent", "passed"),
    [
      ("2026-10-27", 15, False, False),
      ("2026-10-26", campaign.SWITCH_URGENT_DAYS, True, False),
      ("2026-10-12", 0, True, False),
      ("2026-10-11", -1, True, True),
    ],
  )
  def test_turns_urgent_inside_14_days_and_passed_after_the_deadline(self, deadline: str, days_left: int, urgent: bool, passed: bool) -> None:
    state = campaign.switch_state_from([eb("e1", "SEB")], deadline, NOW)
    assert (state["state"], state["days_left"], state["urgent"], state["passed"]) == ("pending", days_left, urgent, passed)

  def test_names_a_row_without_a_bank_name_with_an_empty_string(self) -> None:
    assert campaign.switch_state_from([eb("e1", None)], DEADLINE, NOW)["pending"] == [listed("e1", "")]


CO_1 = UUID(uid("co-1"))


@pytest.mark.asyncio
class TestSwitchStateFor:
  async def test_is_none_while_the_campaign_is_off_without_touching_the_database(
    self, session: AsyncSession, user: User, door: Door, statements: list[str]
  ) -> None:
    door.env(READING_COMPANY_IDS=uid("co-1"))
    statements.clear()
    assert await campaign.switch_state_for(session, CO_1, now=NOW) is None
    assert statements == []

  async def test_is_none_when_the_door_is_closed_no_connector_not_in_the_pilot_no_paid_plan(self, session: AsyncSession, user: User, door: Door) -> None:
    await insert_companies(session, user, "co-1")
    await insert_connections(session, user, eb("e1", "SEB"))
    door.env(SWITCH_DEADLINE=DEADLINE, READING_COMPANY_IDS="*")
    assert await campaign.switch_state_for(session, CO_1, now=NOW) is not None
    door.connector(None)
    assert await campaign.switch_state_for(session, CO_1, now=NOW) is None
    door.connector(object())
    door.env(READING_COMPANY_IDS=uid("co-9"))
    assert await campaign.switch_state_for(session, CO_1, now=NOW) is None
    door.env(READING_COMPANY_IDS="*")
    door.has = False
    assert await campaign.switch_state_for(session, CO_1, now=NOW) is None

  async def test_reads_the_companys_live_rows_once_and_computes_the_state(self, session: AsyncSession, user: User, door: Door, statements: list[str]) -> None:
    await insert_companies(session, user, "co-1", "co-2")
    await insert_connections(
      session,
      user,
      eb("e1", "SEB"),
      op("o1", "Swedbank"),
      # Not read: an attempt, an ended one and another company's.
      op("o2", "Nordea", status="pending"),
      eb("e2", "Nordea", status="revoked", superseded_by=uid("o1")),
      eb("e3", "Nordea", company_id=uid("co-2")),
    )
    door.env(SWITCH_DEADLINE=DEADLINE, READING_COMPANY_IDS=uid("co-1"))
    statements.clear()
    state = await campaign.switch_state_for(session, CO_1, now=NOW)
    assert state is not None
    assert (state["state"], state["pending"], state["open_payments"], state["days_left"]) == ("pending", [listed("e1", "SEB")], 1, 28)
    assert len(statements) == 1


@pytest.mark.asyncio
class TestAdmittedCompanyIdsAndSwitchStatesForCompanies:
  async def test_admits_listed_companies_without_a_capability_read_and_asks_once_for_the_rest_under_a_star(self, session: AsyncSession, door: Door) -> None:
    door.env(READING_COMPANY_IDS="a")
    assert await campaign.admitted_company_ids(session, ["a", "b"]) == {"a"}
    assert door.batches == []
    door.entitled = {"b"}
    door.env(READING_COMPANY_IDS="*")
    assert await campaign.admitted_company_ids(session, ["a", "b", "b"]) == {"b"}
    # Paid grants only, like the door: a cardless trial is not invited to switch.
    assert door.batches == [(["a", "b"], "bank_sync", True)]
    door.env(READING_COMPANY_IDS="")
    assert await campaign.admitted_company_ids(session, ["a"]) == set()
    # With the trials let in the trial counts, like the door, so a trial on Enable Banking is invited too.
    door.env(READING_COMPANY_IDS="*", READING_TRIALS="true")
    await campaign.admitted_company_ids(session, ["a"])
    assert door.batches[1:] == [(["a"], "bank_sync", False)]

  async def test_admits_nobody_without_a_connector(self, session: AsyncSession, door: Door) -> None:
    door.connector(None)
    door.env(READING_COMPANY_IDS="a")
    assert await campaign.admitted_company_ids(session, ["a"]) == set()

  async def test_groups_the_rows_per_company_and_leaves_out_companies_the_door_does_not_admit(self, session: AsyncSession, user: User, door: Door) -> None:
    await insert_companies(session, user, "co-1", "co-2", "co-3")
    await insert_connections(
      session,
      user,
      eb("e1", "SEB"),
      eb("e2", "Swedbank", company_id=uid("co-2")),
      op("o2", "Swedbank", company_id=uid("co-2")),
      eb("e3", "Wise", company_id=uid("co-3")),
      eb("e4", "Nordea", status="revoked", superseded_by=uid("o2")),
    )
    door.env(SWITCH_DEADLINE=DEADLINE, READING_COMPANY_IDS=f"{uid('co-1')},{uid('co-2')}")
    states = await campaign.switch_states_for_companies(session, None, now=NOW)
    assert sorted(states) == sorted([uid("co-1"), uid("co-2")])
    assert (states[uid("co-1")]["state"], states[uid("co-1")]["pending"]) == ("pending", [listed("e1", "SEB")])
    assert (states[uid("co-2")]["state"], states[uid("co-2")]["open_payments"]) == ("done", 1)

  async def test_answers_a_listed_company_without_rows_as_done_and_filters_the_read_to_the_given_companies(
    self, session: AsyncSession, user: User, door: Door
  ) -> None:
    await insert_companies(session, user, "co-1", "co-2")
    await insert_connections(session, user, eb("e2", "SEB", company_id=uid("co-2")))
    door.env(SWITCH_DEADLINE=DEADLINE, READING_COMPANY_IDS=f"{uid('co-1')},{uid('co-2')}")
    states = await campaign.switch_states_for_companies(session, [uid("co-1")], now=NOW)
    assert list(states) == [uid("co-1")]
    assert (states[uid("co-1")]["state"], states[uid("co-1")]["pending"], states[uid("co-1")]["open_payments"]) == ("done", [], 0)

  async def test_is_empty_while_the_campaign_is_off(self, session: AsyncSession, door: Door, statements: list[str]) -> None:
    door.env(READING_COMPANY_IDS="*")
    statements.clear()
    assert await campaign.switch_states_for_companies(session, None) == {}
    assert statements == []


def test_the_deep_link_names_the_connection_on_the_kopplingar_page_with_an_origin_for_mail() -> None:
  assert switch_deep_link("abc") == "/settings/connections?bank_connect_switch=abc"
  assert switch_deep_link("a b", "https://app.test") == "https://app.test/settings/connections?bank_connect_switch=a%20b"
  assert switch_link_for({"pending": [{"connection_id": "x"}]}) == "/settings/connections?bank_connect_switch=x"
  assert switch_link_for({"pending": [{"connection_id": "x"}, {"connection_id": "y"}]}, "https://a") == "https://a/settings/connections"


NOTHING = {"companies": {"pending": 0, "uncovered": 0, "done": 0}, "connections": {"pending": 0, "uncovered": 0, "switched": 0}, "banks": []}


@pytest.mark.asyncio
class TestTheCounter:
  async def test_counts_with_the_uncovered_list_and_answers_every_total(self, session: AsyncSession, user: User) -> None:
    assert await campaign.bank_switch_progress_totals(session) == NOTHING
    await insert_companies(session, user, "co-1")
    # Pleo is on the list the TypeScript hands the RPC.
    await insert_connections(session, user, eb("e1", "Pleo"))
    assert await campaign.bank_switch_progress_totals(session) == {
      "companies": {"pending": 0, "uncovered": 1, "done": 0},
      "connections": {"pending": 0, "uncovered": 1, "switched": 0},
      "banks": [{"bank": "Pleo", "pending": 0, "uncovered": 1, "switched": 0}],
    }

  async def test_progress_answers_the_campaign_the_company_and_the_totals_only_when_asked(self, session: AsyncSession, user: User, door: Door) -> None:
    await insert_companies(session, user, "co-1")
    await insert_connections(session, user, eb("e1", "SEB"))
    door.env(SWITCH_DEADLINE=DEADLINE, READING_COMPANY_IDS=uid("co-1"))
    member = await campaign.get_bank_switch_progress(session, CO_1, totals=False, now=NOW)
    assert member["campaign"] == {"on": True, "deadline": DEADLINE, "days_left": 28, "passed": False}
    assert member["company"]["pending"] == [listed("e1", "SEB")]
    assert member["totals"] is None
    admin = await campaign.get_bank_switch_progress(session, CO_1, totals=True, now=NOW)
    assert admin["totals"]["companies"]["pending"] == 1
    door.env(SWITCH_DEADLINE="")
    assert await campaign.get_bank_switch_progress(session, CO_1, totals=True, now=NOW) == {
      "campaign": {"on": False, "deadline": None, "days_left": None, "passed": False},
      "company": None,
      "totals": None,
    }


@pytest.mark.asyncio
class TestBankSwitchProgressRpc:
  """tests/pg/bank-switch-campaign.pg.test.ts: the classification, over rows no other suite shares, so checked exactly."""

  async def test_classifies_every_enable_banking_row_once_per_company_and_per_bank(self, session: AsyncSession, user: User) -> None:
    co_2 = {"company_id": uid("co-2")}
    await insert_companies(session, user, "co-1", "co-2")
    await insert_connections(
      session,
      user,
      # Company 1: Swedbank pending, Wise uncovered, a superseded SEB row (switched by the dialog).
      op("o1", "SEB"),
      eb("e1", "Swedbank"),
      eb("e2", "Wise"),
      eb("e3", "SEB", status="revoked", superseded_by=uid("o1")),
      # Company 2: Nordea anew through Open Payments (the Enable Banking row still active: switched by name), plus a Nordea First
      # Card row, which the uncovered list claims before the name match can.
      op("o2", "Nordea", **co_2),
      eb("e4", "Nordea Bank Abp", **co_2),
      eb("e5", "Nordea First Card", **co_2),
      # Noise: an abandoned Open Payments attempt, an expired Enable Banking row, a revoked one nobody superseded.
      op("o3", "Swedbank", status="pending"),
      eb("e6", "Handelsbanken", status="expired", **co_2),
      eb("e7", "Danske Bank", status="revoked", **co_2),
    )
    assert await campaign.bank_switch_progress_totals(session, ["wise", "paypal", "norwegian", "first card", "juni"]) == {
      "companies": {"pending": 1, "uncovered": 1, "done": 0},
      "connections": {"pending": 1, "uncovered": 2, "switched": 2},
      "banks": [
        {"bank": "Swedbank", "pending": 1, "uncovered": 0, "switched": 0},
        {"bank": "Nordea First Card", "pending": 0, "uncovered": 1, "switched": 0},
        {"bank": "Wise", "pending": 0, "uncovered": 1, "switched": 0},
        {"bank": "Nordea Bank Abp", "pending": 0, "uncovered": 0, "switched": 1},
        {"bank": "SEB", "pending": 0, "uncovered": 0, "switched": 1},
      ],
    }

  async def test_counts_a_company_as_done_once_nothing_is_left_and_treats_every_bank_as_covered_without_the_list(
    self, session: AsyncSession, user: User
  ) -> None:
    await insert_companies(session, user, "co-1", "co-2")
    await insert_connections(
      session, user, op("o1", "Swedbank"), eb("e1", "Swedbank", status="revoked", superseded_by=uid("o1")), eb("e2", "Wise", company_id=uid("co-2"))
    )
    with_list = await campaign.bank_switch_progress_totals(session, ["wise"])
    assert with_list["companies"] == {"pending": 0, "uncovered": 1, "done": 1}
    bare = await campaign.bank_switch_progress_totals(session, [])
    assert bare["companies"] == {"pending": 1, "uncovered": 0, "done": 1}
    assert {"bank": "Wise", "pending": 1, "uncovered": 0, "switched": 0} in bare["banks"]

  async def test_a_superseded_row_is_switched_whatever_the_banks_name_and_a_superseded_open_payments_row_claims_nothing(
    self, session: AsyncSession, user: User
  ) -> None:
    """No TS case: the two halves of the RPC the cases above leave to the name match."""
    await insert_companies(session, user, "co-1")
    await insert_connections(
      session,
      user,
      op("o1", "Skandinaviska Enskilda Banken"),
      eb("e1", "SEB", status="revoked", superseded_by=uid("o1")),
      op("o2", "Swedbank", status="expired", superseded_by=uid("o1")),
      eb("e2", "Swedbank"),
    )
    totals = await campaign.bank_switch_progress_totals(session, [])
    assert totals["connections"] == {"pending": 1, "uncovered": 0, "switched": 1}
    assert [(bank["bank"], bank["pending"], bank["switched"]) for bank in totals["banks"]] == [("Swedbank", 1, 0), ("SEB", 0, 1)]
