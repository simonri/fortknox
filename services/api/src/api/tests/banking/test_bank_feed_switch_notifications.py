"""Port of src/lib/bank-feed/__tests__/switch-notifications.test.ts (31 cases) and of the send log half of
tests/pg/bank-switch-campaign.pg.test.ts. The log rows, the byrå check and the company's name are real; the provider, the
recipients (a channels stub), the brand and the states are replaced as in the TS."""

import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.mailer import brand_sender
from api.mailer import service as mailer
from api.mailer.brand_sender import BrandSender
from api.mailer.service import SendEmailOptions, SendEmailResult
from api.models.user import User
from api.notifications import service as notifications
from api.settings import settings
from api.tests.banking.conftest import refuse, replica
from api.tests.banking.switch_campaign_world import Log, insert_companies
from api.tests.banking.test_open_banking_sync import uid
from api.transactions import bank_feed_switch_campaign, bank_feed_switch_notifications
from api.transactions.bank_feed_switch_notifications import (
  BYRA_NUDGE_COOLDOWN_DAYS,
  SWITCH_REMINDER_RUN_BUDGET_MS,
  byra_nudge_allowed,
  campaign_mail_due,
  is_byra_managed,
  reminder_kind_due,
  run_bank_switch_reminder_cron,
  send_bank_switch_mail,
  send_byra_nudge,
  uncovered_mail_due,
)
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 10, 26, 6, 30, tzinfo=UTC)
DEADLINE = "2026-11-09"
CONNECTION = "11111111-1111-4111-8111-111111111111"
CO_1, CO_2, CO_3 = uid("co-1"), uid("co-2"), uid("co-3")
SENT = SendEmailResult(success=True, message_id="m-1")
UNCLEAR = SendEmailResult(success=False, error="socket hang up", outcome_unknown=True)
SENT_NOTHING = {"announcement": 0, "reminder": 0, "sunset": 0, "uncovered": 0}


def state(**overrides: Any) -> dict[str, Any]:
  return {
    "state": "pending",
    "pending": [{"connection_id": CONNECTION, "bank_name": "Swedbank"}],
    "uncovered": [],
    "open_payments": 0,
    "deadline": DEADLINE,
    "days_left": 14,
    "passed": False,
    "urgent": True,
    **overrides,
  }


type Answer = SendEmailResult | Exception


class World:
  def __init__(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.monkeypatch = session, monkeypatch
    self.log = Log()
    self.configured = True
    self.mails: list[SendEmailOptions] = []
    self.answers: list[Answer] = []
    self.default: Answer = SENT
    self.on_send: Callable[[], Awaitable[None]] | None = None
    self.recipients: dict[str, list[str]] = {}
    self.sender = BrandSender(from_name=None, from_address=None, reply_to=None, brand=None)
    self.states: dict[str, dict[str, Any]] = {}
    self.states_asked = 0

  # The email service.
  def is_configured(self) -> bool:
    return self.configured

  async def send_email(self, options: SendEmailOptions) -> SendEmailResult:
    self.mails.append(options)
    if self.on_send:
      await self.on_send()
    answer = self.answers.pop(0) if self.answers else self.default
    if isinstance(answer, Exception):
      raise answer
    return answer

  async def admins(self, _session: Any, company_id: str) -> list[str]:
    return self.recipients.get(company_id, ["anna@example.se", "bo@example.se"])

  async def sender_for(self, _company_id: str) -> BrandSender:
    return self.sender

  async def switch_states(self, _session: Any, company_ids: Any, *, now: Any = None) -> dict[str, dict[str, Any]]:
    assert company_ids is None
    self.states_asked += 1
    return self.states

  async def logged(self) -> list[tuple[str, str, int]]:
    rows = await self.session.execute(text("SELECT company_id::text, kind, recipient_count FROM bank_switch_notifications ORDER BY company_id, sent_at"))
    return [(r[0], r[1], r[2]) for r in rows]

  async def log_mail(self, company_id: str, *kinds: str, sent_at: datetime = NOW - timedelta(days=30)) -> None:
    for kind in kinds:
      await self.session.execute(
        text("INSERT INTO bank_switch_notifications (company_id, kind, sent_at) VALUES (:c, :k, :at)"), {"c": company_id, "k": kind, "at": sent_at}
      )

  async def clear_log(self) -> None:
    await self.session.execute(text("DELETE FROM bank_switch_notifications"))
    self.mails.clear()
    self.log.errors.clear()

  async def send(self, kind: Any, switch_state: dict[str, Any] | None = None) -> dict[str, Any]:
    return await send_bank_switch_mail(self.session, company_id=CO_1, kind=kind, state=switch_state or state(), log=self.log)

  async def run(self, **options: Any) -> dict[str, Any]:
    @asynccontextmanager
    async def opened() -> AsyncIterator[AsyncSession]:
      yield self.session

    return await run_bank_switch_reminder_cron(opened, self.log, **{"now": NOW, **options})


@pytest_asyncio.fixture
async def world(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  world = World(session, monkeypatch)
  await insert_companies(session, user, "co-1", "co-2", "co-3")
  async with replica(session):
    await session.execute(
      text("INSERT INTO company_settings (company_id, user_id, company_name) VALUES (:c, :u, 'Exempelbolaget AB')"), {"c": CO_1, "u": user.id}
    )
  monkeypatch.setattr(mailer, "get_email_service", lambda: world)
  monkeypatch.setattr(notifications, "resolve_company_admin_emails", world.admins)
  monkeypatch.setattr(brand_sender, "get_sender_for_company", world.sender_for)
  monkeypatch.setattr(brand_sender, "get_base_url_for_brand", lambda brand: f"https://{brand.domain}" if brand else "https://app.gnubok.se")
  monkeypatch.setattr(bank_feed_switch_campaign, "switch_states_for_companies", world.switch_states)
  monkeypatch.setattr(settings, "OPENPAYMENTS_SWITCH_DEADLINE", DEADLINE)
  monkeypatch.setattr(settings, "OPENPAYMENTS_SWITCH_MAILS", "true")
  return world


async def put_on_team(session: AsyncSession, user: User, company_id: str, kind: str) -> None:
  team_id: UUID = uuid4()
  async with replica(session):
    await session.execute(text("INSERT INTO teams (id, name, kind, created_by) VALUES (:id, 'Teamet', :k, :u)"), {"id": team_id, "k": kind, "u": user.id})
    await session.execute(text("UPDATE companies SET team_id = :t WHERE id = :c"), {"t": team_id, "c": company_id})


class TestReminderKindDue:
  @pytest.mark.parametrize(
    ("days_left", "kind"),
    [
      (20, None),
      (14, "reminder_14"),
      (10, "reminder_14"),
      (7, "reminder_7"),
      (3, "reminder_3"),
      (2, "reminder_3"),
      (1, "reminder_1"),
      (0, "reminder_1"),
      (-3, "reminder_1"),
    ],
  )
  def test_is_none_more_than_14_days_out_then_the_reminder_of_the_smallest_threshold_the_day_is_inside(self, days_left: int, kind: str | None) -> None:
    assert reminder_kind_due(days_left, set()) == kind

  def test_never_repeats_a_reminder_and_never_sends_two_for_one_day(self) -> None:
    assert reminder_kind_due(10, {"reminder_14"}) is None
    assert reminder_kind_due(5, {"reminder_14"}) == "reminder_7"
    assert reminder_kind_due(5, {"reminder_7"}) is None
    assert reminder_kind_due(1, {"reminder_14", "reminder_7", "reminder_3", "reminder_1"}) is None

  def test_counts_a_mail_that_went_inside_a_threshold_as_that_thresholds_reminder(self) -> None:
    # The announcement went with 5 days left: it covers the 7-day reminder.
    assert reminder_kind_due(4, {"announcement"}, 5) is None
    assert reminder_kind_due(3, {"announcement"}, 5) == "reminder_3"
    # The 3-day reminder went with 3 days left; the next is the last day's.
    assert reminder_kind_due(2, {"announcement", "reminder_3"}, 3) is None
    assert reminder_kind_due(1, {"announcement", "reminder_3"}, 3) == "reminder_1"
    assert reminder_kind_due(0, {"announcement", "reminder_3", "reminder_1"}, 1) is None
    # An announcement 20 days out covers nothing inside 14 days.
    assert reminder_kind_due(14, {"announcement"}, 20) == "reminder_14"


def test_the_uncovered_mail_is_the_one_announcement_until_the_deadline_day_and_nothing_after_it() -> None:
  assert uncovered_mail_due(5, set()) == "announcement"
  assert uncovered_mail_due(0, set()) == "announcement"
  assert uncovered_mail_due(3, {"announcement"}) is None
  assert uncovered_mail_due(-1, set()) is None


def test_the_campaign_announces_first_then_the_reminders_through_the_deadline_day_then_only_the_one_sunset_mail() -> None:
  most = {"announcement", "reminder_14", "reminder_7", "reminder_3"}
  assert campaign_mail_due(20, set()) == "announcement"
  assert campaign_mail_due(10, {"announcement"}) == "reminder_14"
  assert campaign_mail_due(1, most) == "reminder_1"
  # The deadline day itself: the feed still runs, so it is still "i dag är sista dagen".
  assert campaign_mail_due(0, most) == "reminder_1"
  assert campaign_mail_due(0, {"announcement", "reminder_1"}) is None
  # The day the feed stops: the sunset mail, whatever went before.
  assert campaign_mail_due(-1, {*most, "reminder_1"}) == "sunset"
  assert campaign_mail_due(-1, set()) == "sunset"
  # A run that missed the day sends it later; once sent, nothing more ever.
  assert campaign_mail_due(-3, {"announcement"}) == "sunset"
  assert campaign_mail_due(-1, {"sunset"}) is None
  assert campaign_mail_due(-30, {"announcement", "sunset"}) is None


def test_a_byra_may_nudge_the_first_time_and_every_seven_days() -> None:
  assert byra_nudge_allowed(None, NOW) is True
  assert byra_nudge_allowed((NOW - timedelta(days=6)).isoformat(), NOW) is False
  assert byra_nudge_allowed((NOW - timedelta(days=BYRA_NUDGE_COOLDOWN_DAYS)).isoformat(), NOW) is True
  assert byra_nudge_allowed("not a date", NOW) is True


@pytest.mark.asyncio
async def test_a_company_is_byra_managed_on_a_byra_team_only(session: AsyncSession, user: User, world: World) -> None:
  await put_on_team(session, user, CO_1, "byra")
  await put_on_team(session, user, CO_2, "personal")
  assert [await is_byra_managed(session, c) for c in (CO_1, CO_2, CO_3)] == [True, False, False]


@pytest.mark.asyncio
class TestSendBankSwitchMail:
  async def test_mails_the_owners_and_admins_in_one_send_in_the_companys_brand_and_logs_the_kind(self, session: AsyncSession, user: User, world: World) -> None:
    world.sender = BrandSender(
      from_name="Siffra",
      from_address="noreply@post.siffra.se",
      reply_to="support@siffra.se",
      brand=SimpleNamespace(domain="app.siffra.se"),  # type: ignore[arg-type]
    )
    await put_on_team(session, user, CO_1, "byra")
    assert await world.send("announcement") == {"outcome": "sent", "recipients": 2}
    [mail] = world.mails
    assert mail.to == ["anna@example.se", "bo@example.se"]
    assert (mail.from_name, mail.from_address, mail.reply_to) == ("Siffra", "noreply@post.siffra.se", "support@siffra.se")
    assert "Swedbank" in mail.subject
    assert "Exempelbolaget AB" in mail.subject
    # The deep link in the brand's domain, and the byrå note since the company is a client.
    assert f"https://app.siffra.se/settings/connections?bank_connect_switch={CONNECTION}" in mail.html
    assert mail.text is not None
    assert "inte av byrån" in mail.text
    assert await world.logged() == [(CO_1, "announcement", 2)]

  async def test_answers_no_recipient_without_sending_and_not_configured_without_the_email_integration(self, world: World) -> None:
    world.recipients[CO_1] = []
    assert await world.send("reminder_7") == {"outcome": "no_recipient", "recipients": 0}
    world.recipients.clear()
    world.configured = False
    assert await world.send("reminder_7") == {"outcome": "not_configured", "recipients": 0}
    assert world.mails == []
    assert await world.logged() == []

  async def test_commits_the_log_row_before_the_mail_is_handed_over_so_a_run_killed_in_between_finds_it(self, session: AsyncSession, world: World) -> None:
    async def killed_here() -> None:
      # Nothing pends in the transaction: what a kill now would roll back does not hold the row.
      assert not session.in_transaction()
      assert await world.logged() == [(CO_1, "reminder_7", 2)]

    world.on_send = killed_here
    assert await world.send("reminder_7") == {"outcome": "sent", "recipients": 2}
    # Two runs at the same moment are one mail at the provider: same company, kind and day.
    assert [mail.idempotency_key for mail in world.mails] == [f"bank-switch:{CO_1}:reminder_7:14"]

  async def test_takes_the_log_row_off_again_when_the_provider_refused_the_mail_so_the_next_run_tries_again(self, world: World) -> None:
    world.default = SendEmailResult(success=False, error="invalid recipient", outcome_unknown=False)
    await world.log_mail(CO_1, "announcement")
    assert await world.send("reminder_3") == {"outcome": "failed", "recipients": 2, "reason": "invalid recipient"}
    assert len(world.mails) == 1
    assert [kind for _, kind, _ in await world.logged()] == ["announcement"]
    assert [message for message, _ in world.log.warnings] == ["bank switch mail not sent"]

  # A service that cannot tell is read as unknown too.
  UNCLEAR_ANSWERS = (UNCLEAR, SendEmailResult(success=False, error="boom"), TimeoutError("timeout"))

  async def test_asks_once_more_with_the_same_key_on_an_unclear_answer_and_a_clear_second_answer_settles_it(self, world: World) -> None:
    world.answers = [UNCLEAR, SENT]
    assert await world.send("reminder_7") == {"outcome": "sent", "recipients": 2}
    # The provider answers a key it has seen with the first request's result: never a second mail.
    assert [mail.idempotency_key for mail in world.mails] == [f"bank-switch:{CO_1}:reminder_7:14"] * 2
    assert await world.logged() == [(CO_1, "reminder_7", 2)]

  @pytest.mark.parametrize("answer", UNCLEAR_ANSWERS)
  @pytest.mark.parametrize("kind", ["announcement", "reminder_14", "reminder_7", "reminder_3"])
  async def test_keeps_the_log_row_of_a_mail_a_later_one_follows_when_the_answer_stays_unclear(self, world: World, kind: str, answer: Answer) -> None:
    world.default = answer
    result = await world.send(kind)
    assert (result["outcome"], result["recipients"]) == ("failed", 2)
    assert len(world.mails) == 2
    assert await world.logged() == [(CO_1, kind, 2)]
    # A mail that may be missing is an error, not a warning.
    assert len(world.log.errors) == 1

  @pytest.mark.parametrize("answer", UNCLEAR_ANSWERS)
  @pytest.mark.parametrize(("kind", "days_left"), [("reminder_1", 1), ("sunset", -1)])
  async def test_takes_the_log_row_off_the_last_days_reminder_and_the_sunset_mail_when_the_answer_stays_unclear(
    self, world: World, kind: str, days_left: int, answer: Answer
  ) -> None:
    """A duplicate costs less than a company never told its bank feed stops."""
    world.default = answer
    assert (await world.send(kind, state(days_left=days_left)))["outcome"] == "failed"
    assert len(world.mails) == 2
    assert await world.logged() == []
    [(message, fields)] = world.log.errors
    assert message == "bank switch mail got no clear answer twice; the next run sends it again, so it may arrive twice"
    assert (fields["companyId"], fields["kind"]) == (CO_1, kind)

  async def test_does_not_send_when_the_log_row_cannot_be_written(self, session: AsyncSession, world: World) -> None:
    async with refuse(session, "bank_switch_notifications", "INSERT", "insert refused"):
      assert await world.send("announcement") == {"outcome": "failed", "recipients": 2, "reason": "insert refused"}
    assert world.mails == []

  async def test_links_to_kopplingar_not_a_connection_when_several_banks_wait(self, world: World) -> None:
    await world.send("announcement", state(pending=[{"connection_id": "a", "bank_name": "Swedbank"}, {"connection_id": "b", "bank_name": "SEB"}]))
    assert 'https://app.gnubok.se/settings/connections"' in world.mails[0].html
    assert "bank_connect_switch" not in world.mails[0].html


@pytest.mark.asyncio
class TestSendByraNudge:
  async def test_refuses_a_client_with_nothing_pending_and_one_nudged_within_seven_days(self, session: AsyncSession, world: World) -> None:
    for nothing in (state(state="done", pending=[]), None):
      assert (await send_byra_nudge(session, company_id=CO_1, state=nothing, now=NOW))["outcome"] == "not_pending"
    await world.log_mail(CO_1, "byra_nudge", sent_at=NOW - timedelta(days=1))
    result = await send_byra_nudge(session, company_id=CO_1, state=state(), now=NOW)
    assert (result["outcome"], result["recipients"]) == ("recently_sent", 0)
    assert result["last_sent_at"] == "2026-10-25T06:30:00+00:00"
    assert world.mails == []

  async def test_does_not_block_the_byra_for_a_week_after_a_nudge_whose_answer_stayed_unclear(self, session: AsyncSession, world: World) -> None:
    world.default = UNCLEAR
    assert (await send_byra_nudge(session, company_id=CO_1, state=state(), now=NOW, log=world.log))["outcome"] == "failed"
    assert await world.logged() == []

  async def test_sends_the_announcement_as_a_byra_nudge_and_logs_it_under_that_kind(self, session: AsyncSession, world: World) -> None:
    # Another kind of mail yesterday is no nudge.
    await world.log_mail(CO_1, "announcement", sent_at=NOW - timedelta(days=1))
    assert await send_byra_nudge(session, company_id=CO_1, state=state(), now=NOW) == {"outcome": "sent", "recipients": 2, "last_sent_at": None}
    assert (CO_1, "byra_nudge", 2) in await world.logged()


@pytest.mark.asyncio
class TestRunBankSwitchReminderCron:
  async def test_does_nothing_while_the_campaign_is_off(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "OPENPAYMENTS_SWITCH_DEADLINE", "")
    result = await world.run()
    assert (result["campaign"], result["mails"], result["deadline"], result["sent"]) == (False, False, None, SENT_NOTHING)
    assert world.states_asked == 0

  async def test_counts_but_sends_nothing_while_the_mails_are_off(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "OPENPAYMENTS_SWITCH_MAILS", "")
    world.states = {CO_1: state(), CO_2: state(state="done", pending=[]), CO_3: state(state="uncovered", pending=[])}
    result = await world.run()
    assert (result["campaign"], result["mails"], result["deadline"], result["days_left"]) == (True, False, DEADLINE, 14)
    assert result["companies"] == {"pending": 1, "uncovered": 1, "done": 1}
    assert result["sent"] == SENT_NOTHING
    assert result["totals"] is not None
    assert world.mails == []

  async def test_sends_the_announcement_once_per_pending_company_and_only_that_on_the_first_day(self, world: World) -> None:
    world.states = {CO_1: state(), CO_2: state(state="done", pending=[])}
    assert (await world.run())["sent"] == {**SENT_NOTHING, "announcement": 1}
    assert len(world.mails) == 1
    assert await world.logged() == [(CO_1, "announcement", 2)]

  async def test_sends_the_reminders_at_14_7_3_and_1_days_each_once_and_nothing_on_the_other_days(self, world: World) -> None:
    await world.log_mail(CO_1, "announcement")
    kinds: list[str | None] = []
    for days_left in (20, 14, 10, 7, 5, 3, 2, 1, 0):
      day = datetime(2026, 11, 9, 6, 30, tzinfo=UTC) - timedelta(days=days_left)
      world.states = {CO_1: state(days_left=days_left)}
      world.mails.clear()
      result = await world.run(now=day)
      await world.session.execute(text("UPDATE bank_switch_notifications SET sent_at = :d WHERE sent_at > now() - interval '1 hour'"), {"d": day})
      if result["sent"]["reminder"]:
        assert "Påminnelse" in world.mails[0].subject
        kinds.append((await world.logged())[-1][1])
      else:
        assert result["skipped"]["already"] == 1
        kinds.append(None)
    assert kinds == [None, "reminder_14", None, "reminder_7", None, "reminder_3", None, "reminder_1", None]

  async def test_catches_up_on_a_missed_day_with_the_current_threshold_only_and_sends_the_sunset_mail_after_the_deadline(self, world: World) -> None:
    await world.log_mail(CO_1, "announcement")
    world.states = {CO_1: state(days_left=5)}
    assert (await world.run())["sent"]["reminder"] == 1
    assert "5 dagar kvar" in (world.mails[0].text or "")
    world.mails.clear()
    world.states = {CO_1: state(days_left=-2, passed=True)}
    assert (await world.run())["sent"] == {**SENT_NOTHING, "sunset": 1}
    assert "Från i dag hämtar den gamla kopplingen inga transaktioner" in world.mails[0].subject

  async def test_sends_the_sunset_mail_once_per_pending_company_on_the_day_the_feed_stops_and_nothing_after(self, world: World) -> None:
    gone = {"days_left": -1, "passed": True}
    world.states = {
      CO_1: state(**gone),
      CO_2: state(**gone),
      CO_3: state(state="uncovered", pending=[], uncovered=[{"connection_id": "w", "bank_name": "Wise"}], **gone),
    }
    # co-1 got every reminder, co-2 never even the announcement: both get the one final mail.
    await world.log_mail(CO_1, "announcement", "reminder_14", "reminder_7", "reminder_3", "reminder_1")
    assert (await world.run())["sent"] == {**SENT_NOTHING, "sunset": 2}
    assert [row for row in await world.logged() if row[1] == "sunset"] == [(CO_1, "sunset", 2), (CO_2, "sunset", 2)]
    assert all("Från i dag hämtar den gamla kopplingen inga transaktioner" in mail.subject for mail in world.mails)
    # The day after: the log holds the sunset mail, nothing goes again.
    world.mails.clear()
    world.states = {c: state(days_left=-2, passed=True) for c in (CO_1, CO_2)}
    after = await world.run()
    assert (after["sent"], after["skipped"]["already"]) == (SENT_NOTHING, 2)
    assert world.mails == []

  async def test_sends_a_campaign_that_starts_5_days_out_4_mails_in_all_the_announcement_covers_the_7_day_reminder(self, world: World) -> None:
    # The mails start on 4 November (5 days left) and the feed stops on the 10th.
    kinds: list[str | None] = []
    for days_left in (5, 4, 3, 2, 1, 0, -1):
      day = datetime(2026, 11, 9, 6, 30, tzinfo=UTC) - timedelta(days=days_left)
      world.states = {CO_1: state(days_left=days_left, passed=days_left < 0)}
      before = len(await world.logged())
      await world.run(now=day)
      await world.session.execute(text("UPDATE bank_switch_notifications SET sent_at = :d WHERE sent_at > now() - interval '1 hour'"), {"d": day})
      logged = await world.logged()
      kinds.append(logged[-1][1] if len(logged) > before else None)
    assert kinds == ["announcement", None, "reminder_3", None, "reminder_1", None, "sunset"]

  async def test_mails_a_company_whose_banks_the_new_provider_does_not_reach_once_before_the_deadline_to_the_file_import(self, world: World) -> None:
    uncovered = state(state="uncovered", pending=[], uncovered=[{"connection_id": "w-1", "bank_name": "Wise"}], days_left=5)
    world.states = {CO_1: uncovered}
    assert (await world.run())["sent"] == {**SENT_NOTHING, "uncovered": 1}
    assert await world.logged() == [(CO_1, "announcement", 2)]
    [mail] = world.mails
    assert mail.subject == "Kopplingen till Wise slutar hämta transaktioner 9 nov. 2026 - Exempelbolaget AB"
    assert mail.text is not None
    assert "importera det under Importera, Bankfil" in mail.text
    assert "Importera bankfil: https://app.gnubok.se/import?mode=bank" in mail.text
    assert "Byt till ny koppling" not in mail.text

    # Told once: no reminder, and nothing on or after the day the feed stops.
    world.mails.clear()
    for days_left in (3, 1, 0, -1):
      world.states = {CO_1: {**uncovered, "days_left": days_left, "passed": days_left < 0}}
      assert (await world.run())["sent"]["uncovered"] == 0
    world.states = {CO_2: {**uncovered, "days_left": -1, "passed": True}}
    assert (await world.run())["sent"]["uncovered"] == 0
    assert world.mails == []

  async def test_names_the_banks_the_new_provider_does_not_reach_in_the_switch_mail_of_a_company_that_also_banks_there(self, world: World) -> None:
    world.states = {CO_1: state(uncovered=[{"connection_id": "p-1", "bank_name": "PayPal"}])}
    await world.run()
    body = world.mails[0].text or ""
    assert "Byt bankkoppling: " in body
    assert "PayPal nås inte av den nya leverantören: efter 9 nov. 2026 importerar du kontoutdrag därifrån som fil under Importera, Bankfil." in body

  async def test_counts_companies_without_recipients_and_failed_sends_without_stopping_the_run(self, world: World) -> None:
    world.states = {CO_1: state(), CO_2: state(), CO_3: state()}
    world.recipients[CO_2] = []
    world.answers = [SendEmailResult(success=False, error="boom", outcome_unknown=False)]
    result = await world.run()
    assert (result["sent"]["announcement"], result["failed"], result["skipped"]["no_recipient"]) == (1, 1, 1)

  async def test_stops_starting_companies_at_the_runs_deadline_before_writing_any_log_row_and_reports_the_rest(
    self, world: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """A kill between writing a company's log row and handing its mail over would lose that mail without a trace."""
    world.states = {CO_1: state(), CO_2: state(), CO_3: state()}
    started_at = time.time() * 1000
    clock = [started_at]
    monkeypatch.setattr(bank_feed_switch_notifications, "time", SimpleNamespace(time=lambda: clock[0] / 1000))

    async def used_up() -> None:
      clock[0] = started_at + SWITCH_REMINDER_RUN_BUDGET_MS + 1

    world.on_send = used_up
    result = await world.run(started_at=started_at)
    assert (result["sent"]["announcement"], result["not_reached"]) == (1, 2)
    assert len(await world.logged()) == 1
    assert world.log.errors == [("bank switch reminders ran out of time before every company was reached", {"notReached": 2, "reached": 1})]

  async def test_survives_a_counter_that_cannot_be_read(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(session: AsyncSession) -> dict[str, Any]:
      await session.execute(text("SELECT no_such_function()"))
      return {}

    monkeypatch.setattr(bank_feed_switch_campaign, "bank_switch_progress_totals", broken)
    world.states = {CO_1: state()}
    result = await world.run()
    assert (result["totals"], result["campaign"], result["sent"]["announcement"]) == (None, True, 1)


@pytest.mark.asyncio
class TestTheSendLog:
  """bank_switch_notifications in tests/pg/bank-switch-campaign.pg.test.ts; its role and RLS cases have no counterpart (PLAN 4.1)."""

  async def test_takes_every_kind_of_mail_and_refuses_an_unknown_one(self, session: AsyncSession, world: World) -> None:
    kinds = ("announcement", "reminder_14", "reminder_7", "reminder_3", "reminder_1", "sunset", "byra_nudge")
    await world.log_mail(CO_1, *kinds)
    assert {kind for _, kind, _ in await world.logged()} == set(kinds)
    with pytest.raises(IntegrityError) as refused:
      async with session.begin_nested():
        await world.log_mail(CO_1, "nagging")
    assert refused.value.orig is not None
    assert getattr(refused.value.orig, "sqlstate", None) == "23514"
