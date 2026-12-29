"""Port of the aktiebok cases of src/lib/bolaget/__tests__/services.test.ts (registerShareEvent 15, the two phases of the register 13,
completeShareRegisterSetup 5), and the share classes and the settings, which had none of their own. The register, the people, the roles
of the members and the triggers are real."""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.dates import add_days_iso, today_iso_stockholm
from api.corporate import repository
from api.corporate.share_register import (
  complete_share_register_setup,
  create_share_class,
  load_share_capital_reconciliation,
  load_share_register_data,
  register_share_event,
  set_avstamningsbolag,
  update_share_class,
)
from api.models.user import User
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FOUNDED = "2020-01-10"
LATER = "2026-10-01"
UNKNOWN = "00000000-0000-4000-8000-000000000000"


def codes(outcome: OperationOutcome) -> list[str]:
  found: list[str] = outcome.preview["warning_codes"] if outcome.dry_run else [w["code"] for w in outcome.warnings]
  return found


class World:
  """An aktiebolag with class A (hembudsförbehåll), whose people of the registers are Anna and Bo Ek."""

  def __init__(self, session: AsyncSession, company_id: UUID, user_id: UUID) -> None:
    self.session, self.company_id = session, company_id
    self.ctx = OperationContext(session=session, company_id=company_id, user_id=user_id, log=structlog.get_logger())
    self.anna = self.bo = self.class_a = ""

  async def party(self, name: str, *, kind: str = "person", origin: str = "bolaget") -> str:
    sql = "INSERT INTO parties (company_id, user_id, display_name, kind, origin) VALUES (:c, :u, :n, :k, :o) RETURNING id"
    return str(await scalar(self.session, sql, c=self.company_id, u=self.ctx.user_id, n=name, k=kind, o=origin))

  async def member(self, role: str) -> OperationContext:
    user_id = await insert_user(self.session)
    await insert_company_member(self.session, self.company_id, user_id, role)
    return OperationContext(session=self.session, company_id=self.company_id, user_id=user_id, log=self.ctx.log)

  async def preview(self, kind: str, **input_: Any) -> OperationOutcome:
    return await register_share_event(self.ctx, {"kind": kind, **input_}, dry_run=True)

  async def enter(self, kind: str, **input_: Any) -> OperationOutcome:
    return await register_share_event(self.ctx, {"kind": kind, **input_}, dry_run=False)

  async def founded(self, shares: int = 100) -> str:
    outcome = await self.enter("bildande", event_date=FOUNDED, to_party_id=self.anna, share_count=shares)
    assert outcome.ok, outcome
    event_id: str = outcome.data["share_register_event_id"]
    return event_id

  async def in_use(self) -> None:
    outcome = await complete_share_register_setup(self.ctx, {}, dry_run=False)
    assert outcome.ok, outcome

  async def capital(self, aktiekapital: int, antal_aktier: int) -> None:
    await self.session.execute(
      text("""
        INSERT INTO company_settings (company_id, aktiekapital, antal_aktier) VALUES (:c, :k, :a)
        ON CONFLICT (company_id) DO UPDATE SET aktiekapital = EXCLUDED.aktiekapital, antal_aktier = EXCLUDED.antal_aktier
      """),
      {"c": self.company_id, "k": aktiekapital, "a": antal_aktier},
    )

  async def rows(self, columns: str, table: str = "share_register_events") -> Sequence[Any]:
    order = "ORDER BY event_number" if table == "share_register_events" else ""
    return (await self.session.execute(text(f"SELECT {columns} FROM {table} WHERE company_id = :c {order}"), {"c": self.company_id})).all()

  async def kinds(self) -> list[str]:
    return [row.kind for row in await self.rows("kind")]


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> World:
  world = World(session, company, user.id)
  world.anna, world.bo = await world.party("Anna"), await world.party("Bo Ek")
  created = await create_share_class(world.ctx, {"code": "A", "votes_per_share": 1, "forbehall_hembud": True})
  world.class_a = created.data["id"]
  return world


class TestRegisterShareEvent:
  async def test_refuses_an_entry_dated_in_the_future_before_reading_anything(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(repository, "share_events", None)
    outcome = await world.preview("anteckning", event_date=add_days_iso(today_iso_stockholm(), 1), note="x")
    assert (outcome.code, outcome.message_sv) == ("BOLAGET_DATES_INVALID", "En anteckning i aktieboken kan inte dateras framåt i tiden.")

  async def test_takes_no_entries_for_an_avstamningsbolag(self, world: World) -> None:
    await set_avstamningsbolag(world.ctx, True)
    assert (await world.preview("anteckning", event_date="2026-01-01", note="x")).code == "SHARE_REGISTER_AVSTAMNINGSBOLAG"
    await set_avstamningsbolag(world.ctx, False)
    assert (await world.preview("anteckning", event_date="2026-01-01", note="x")).ok

  async def test_previews_a_gift_of_the_holders_lowest_block_with_holdings_before_and_after_and_the_forbehall_warning(self, world: World) -> None:
    await world.founded()
    outcome = await world.preview("overlatelse", event_date=LATER, from_party_id=world.anna, to_name="Cia Al", share_count=30, transfer_reason="gava")
    expected = {
      "kind": "overlatelse",
      "kind_label": "Överlåtelse",
      "range_start": 1,
      "range_end": 30,
      "share_count": 30,
      "share_class": "A",
      "creates_share_class": None,
      "to": {"name": "Cia Al", "kind": "person"},
      "counterparty": None,
      "total_shares_before": 100,
      "total_shares_after": 100,
      "holders_changed": [
        {"party_id": world.anna, "new_party": False, "shares_before": 100, "shares_after": 70},
        {"party_id": None, "new_party": True, "shares_before": 0, "shares_after": 30},
      ],
      "warning_codes": ["SHARE_REGISTER_FORBEHALL_OPEN", "BOLAGET_PERSONNUMMER_MISSING"],
    }
    assert expected.items() <= outcome.preview.items()
    assert "förbehåll" in outcome.preview["warnings"][0]
    assert "personnummer" in outcome.preview["warnings"][1]
    assert await world.kinds() == ["bildande"]
    assert len(await world.rows("id", "parties")) == 2
    await update_share_class(world.ctx, world.class_a, {"forbehall_hembud": False}, dry_run=False)
    gift = {"event_date": LATER, "from_party_id": world.anna, "to_name": "Cia Al", "share_count": 30, "transfer_reason": "gava"}
    assert codes(await world.preview("overlatelse", **gift)) == ["BOLAGET_PERSONNUMMER_MISSING"]

  async def test_refuses_a_transfer_of_shares_the_holder_does_not_have_in_swedish(self, world: World) -> None:
    await world.founded()
    numbers = {"range_start": 90, "range_end": 120}
    outcome = await world.preview("overlatelse", event_date=LATER, from_party_id=world.anna, to_party_id=world.bo, transfer_reason="kop", **numbers)
    assert outcome.code == "SHARE_REGISTER_NOT_HELD"
    assert "ägs inte" in (outcome.message_sv or "")

  async def test_refuses_a_personnummer_sent_as_a_holders_org_number(self, world: World) -> None:
    await world.founded()
    outcome = await world.preview("nyemission", event_date=LATER, to_name="Cia", to_kind="company", to_org_number="19800101-1234", share_count=10)
    assert outcome.code == "BOLAGET_PERSONNUMMER_IN_APP_ONLY"

  async def test_enters_an_issue_on_the_next_free_numbers_to_an_existing_holder(self, world: World) -> None:
    await world.founded()
    outcome = await world.enter("nyemission", event_date=LATER, to_party_id=world.anna, share_count=50, price_total=Decimal(5000))
    assert outcome.created
    assert {"event_number": 2, "range_start": 101, "range_end": 150, "share_class_id": world.class_a}.items() <= outcome.data.items()
    assert codes(outcome) == ["SHARE_REGISTER_NOT_REGISTERED"]
    columns = "id, share_class_id, to_party_id, range_start, range_end, price_total, created_by, based_on_event_number, created_via, details"
    row = (await world.rows(columns))[1]
    assert str(row.id) == outcome.data["share_register_event_id"]
    assert (str(row.share_class_id), str(row.to_party_id)) == (world.class_a, world.anna)
    assert (row.range_start, row.range_end, row.price_total, row.based_on_event_number) == (101, 150, 5000, 1)
    assert (row.created_by, row.created_via, row.details) == (world.ctx.user_id, "app", {})

  async def test_answers_the_databases_refusal_by_its_code_and_enters_nothing(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.founded()
    read = repository.share_events

    async def fewer_shares(session: AsyncSession, company_id: UUID) -> Any:
      return [{**e, "range_end": 40} for e in await read(session, company_id)]

    monkeypatch.setattr(repository, "share_events", fewer_shares)
    taken = await world.enter("nyemission", event_date=LATER, to_name="Cia Al", share_count=50)
    assert taken.code == "SHARE_REGISTER_RANGE_TAKEN"

    async def an_older_register(session: AsyncSession, company_id: UUID) -> Any:
      return (await read(session, company_id))[:-1]

    monkeypatch.setattr(repository, "share_events", an_older_register)
    assert (await world.enter("anteckning", event_date=LATER, note="x")).code == "SHARE_REGISTER_STALE"
    assert await world.kinds() == ["bildande"]
    assert len(await world.rows("id", "parties")) == 2

  async def test_refuses_a_member_before_reading_the_register_the_board_keeps_the_aktiebok(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    member = await world.member("member")
    monkeypatch.setattr(repository, "share_events", None)
    outcome = await register_share_event(member, {"kind": "nyemission", "event_date": LATER, "to_party_id": world.anna, "share_count": 10}, dry_run=True)
    assert (outcome.code, outcome.details) == ("FORBIDDEN", {"required_roles": ["owner", "admin"]})
    assert "styrelsen ansvarar" in (outcome.message_sv or "")

  async def test_refuses_an_entry_checked_against_a_register_that_has_moved_on(self, world: World) -> None:
    await world.founded()
    outcome = await world.enter("anteckning", event_date=LATER, note="x", expected_last_event_number=0)
    assert (outcome.code, outcome.details) == ("SHARE_REGISTER_STALE", {"last_event_number": 1})
    assert await world.kinds() == ["bildande"]

  async def test_reads_a_first_share_number_with_a_count_as_the_whole_block_and_refuses_a_count_that_contradicts_the_numbers(self, world: World) -> None:
    await world.founded()
    issue = {"event_date": LATER, "to_party_id": world.anna, "range_start": 101, "share_count": 500}
    block = (await world.preview("nyemission", **issue)).preview
    assert (block["range_start"], block["range_end"], block["share_count"]) == (101, 600, 500)
    clash = await world.preview("nyemission", **issue, range_end=110)
    assert clash.code == "VALIDATION_ERROR"
    assert "(500) stämmer inte med aktienumren 101-110" in (clash.message_sv or "")

  async def test_refuses_a_transfer_to_the_transferor_in_swedish(self, world: World) -> None:
    await world.founded()
    outcome = await world.preview("overlatelse", event_date=LATER, from_party_id=world.anna, to_party_id=world.anna, share_count=10, transfer_reason="kop")
    assert outcome.code == "BOLAGET_PARTY_INVALID"
    assert "samma" in (outcome.message_sv or "")

  async def test_makes_the_entry_for_the_register_person_a_name_already_belongs_to_and_says_so_in_the_preview(self, world: World) -> None:
    await world.founded()
    # Only register people are looked among: never a customer with the same name.
    await world.party("Bo Ek", origin="manual")
    gift = {"event_date": LATER, "from_party_id": world.anna, "to_name": "bo ek", "share_count": 30, "transfer_reason": "gava", "forbehall_cleared": True}
    preview = (await world.preview("overlatelse", **gift)).preview
    assert preview["to"] == {"party_id": world.bo}
    assert preview["matched_parties"] == [{"field": "to", "party_id": world.bo, "name": "Bo Ek"}]
    assert preview["last_event_number"] == 1
    assert preview["holders_changed"] == [
      {"party_id": world.anna, "new_party": False, "shares_before": 100, "shares_after": 70},
      {"party_id": world.bo, "new_party": False, "shares_before": 0, "shares_after": 30},
    ]
    assert "finns redan i bolagets register" in preview["warnings"][0]
    assert preview["warning_codes"] == ["BOLAGET_PARTY_MATCHED_EXISTING"]
    entered = await world.enter("overlatelse", **gift)
    assert entered.data["to_party_id"] == world.bo
    assert (await world.rows("details"))[1].details == {"forbehall_cleared": True}

  async def test_enters_somebody_new_with_a_name_the_registers_already_hold_when_told_so(self, world: World) -> None:
    await world.founded()
    outcome = await world.enter(
      "overlatelse", event_date=LATER, from_party_id=world.anna, to_name="Bo Ek", to_is_new=True, share_count=30, transfer_reason="gava"
    )
    assert outcome.ok
    assert outcome.data["to_party_id"] not in (world.anna, world.bo)
    assert (outcome.data["range_start"], outcome.data["range_end"]) == (1, 30)
    people = await world.rows("id, display_name, kind, origin", "parties")
    assert [(p.display_name, p.kind, p.origin) for p in people if str(p.id) == outcome.data["to_party_id"]] == [("Bo Ek", "person", "bolaget")]

  async def test_previews_a_rattelse_with_the_holders_of_the_entry_it_voids(self, world: World) -> None:
    await world.founded()
    transfer = await world.enter("overlatelse", event_date="2021-01-01", from_party_id=world.anna, to_party_id=world.bo, share_count=40, transfer_reason="kop")
    voided = transfer.data["share_register_event_id"]
    preview = (await world.preview("rattelse", event_date=LATER, corrects_event_id=voided, note="Fel mottagare")).preview
    assert (preview["corrects_event_id"], preview["corrects_event_number"]) == (voided, 2)
    assert preview["holders_changed"] == [
      {"party_id": world.anna, "new_party": False, "shares_before": 60, "shares_after": 100},
      {"party_id": world.bo, "new_party": False, "shares_before": 40, "shares_after": 0},
    ]

  async def test_lets_a_rattelse_void_one_of_two_stored_aktiebrev_entries_that_collide(self, world: World) -> None:
    await world.founded()
    for _ in range(2):
      await world.session.execute(
        text("""
          INSERT INTO share_register_events (company_id, event_date, kind, range_start, range_end, aktiebrev_number, aktiebrev_action)
          VALUES (:c, '2020-02-01', 'aktiebrev', 1, 100, '1', 'issued')
        """),
        {"c": world.company_id},
      )
    second = str((await world.rows("id"))[2].id)
    assert (await world.preview("rattelse", event_date=LATER, corrects_event_id=second, note="Införd två gånger")).ok
    # Any other entry still goes in: the stored collision is not its doing.
    assert (await world.preview("anteckning", event_date=LATER, note="x")).ok
    # A third aktiebrev on the same shares is this entry's doing, and refused.
    brev = {"range_start": 1, "range_end": 100, "aktiebrev_number": "2", "aktiebrev_action": "issued"}
    assert (await world.preview("aktiebrev", event_date=LATER, **brev)).code == "SHARE_REGISTER_NOTE_INVALID"

  async def test_asks_for_what_each_kind_needs(self, world: World) -> None:
    await world.founded()
    held = {"event_date": LATER, "from_party_id": world.anna}
    refusals = [
      ("nyemission", {"share_count": 1}, "BOLAGET_PARTY_INVALID", "Ange vem som får aktierna."),
      ("pant", {"range_start": 1}, "BOLAGET_PARTY_INVALID", "Ange panthavaren."),
      ("nyttjanderatt", {"range_start": 1}, "BOLAGET_PARTY_INVALID", "Ange den som har nyttjanderätten."),
      ("indragning", {"share_count": 1}, "BOLAGET_PARTY_INVALID", "Ange nuvarande ägare av aktierna."),
      ("indragning", held, "SHARE_REGISTER_RANGE_REQUIRED", None),
      ("indragning", {**held, "share_count": 101}, "SHARE_REGISTER_RANGE_REQUIRED", None),
      ("indragning", {**held, "range_start": 5, "range_end": 4}, "SHARE_REGISTER_RANGE_REQUIRED", None),
      ("indragning", {**held, "share_count": 1, "share_class_code": "B"}, "SHARE_CLASS_NOT_FOUND", None),
      ("omvandling", {**held, "share_count": 1}, "SHARE_CLASS_NOT_FOUND", None),
      (
        "omvandling",
        {**held, "share_count": 1, "to_share_class_code": " a "},
        "VALIDATION_ERROR",
        "Aktierna har redan det aktieslaget. Välj ett annat aktieslag att omvandla till.",
      ),
      ("split", {}, "VALIDATION_ERROR", "Ange kvoten (minst 2)."),
      (
        "overlatelse",
        {**held, "to_party_id": world.bo, "share_count": 1},
        "VALIDATION_ERROR",
        "Ange grunden för överlåtelsen (köp, gåva, arv ...).",
      ),
      ("aktiebrev", {"range_start": 1}, "VALIDATION_ERROR", "Ange aktiebrevets nummer och om det utfärdas eller makuleras."),
      ("pant", {"range_start": 1, "counterparty_party_id": world.bo}, "VALIDATION_ERROR", "Ange om anteckningen öppnas eller avslutas."),
      ("rattelse", {"note": "x"}, "SHARE_REGISTER_CORRECTION_INVALID", None),
      ("nyemission", {"to_party_id": UNKNOWN, "share_count": 1}, "BOLAGET_PARTY_NOT_FOUND", "Personen eller företaget finns inte i bolagets register."),
    ]
    for kind, input_, code, message in refusals:
      outcome = await world.preview(kind, **{"event_date": LATER, **input_})
      assert (kind, outcome.code, outcome.message_sv) == (kind, code, message)

  async def test_creates_class_a_with_the_first_issue_of_an_empty_register_and_asks_which_class_when_there_are_two(self, world: World) -> None:
    await world.session.execute(text("DELETE FROM share_classes WHERE company_id = :c"), {"c": world.company_id})
    founding = {"event_date": FOUNDED, "to_party_id": world.anna, "share_count": 100}
    preview = (await world.preview("bildande", **founding)).preview
    assert (preview["share_class"], preview["creates_share_class"]) == ("A", "A")
    entered = await world.enter("bildande", **founding)
    ((class_id, code, votes),) = await world.rows("id, code, votes_per_share", "share_classes")
    assert (entered.data["share_class_id"], code, votes) == (str(class_id), "A", 1)
    await create_share_class(world.ctx, {"code": "B", "votes_per_share": 1})
    assert (await world.preview("nyemission", **{**founding, "event_date": LATER})).code == "SHARE_CLASS_REQUIRED"

  async def test_enters_a_pant_a_split_that_renumbers_every_holder_and_a_conversion(self, world: World) -> None:
    await world.founded()
    pant = await world.enter(
      "pant", event_date="2021-01-01", range_start=1, range_end=10, counterparty_name="Banken AB", counterparty_kind="company", note_status="open"
    )
    assert pant.ok
    preview = (await world.preview("split", event_date="2021-02-01", ratio=10)).preview
    assert preview["holders_changed"] == [{"party_id": world.anna, "new_party": False, "shares_before": 100, "shares_after": 1000}]
    assert (await world.enter("split", event_date="2021-02-01", ratio=10)).ok
    class_b = (await create_share_class(world.ctx, {"code": "B", "votes_per_share": 10})).data["id"]
    converted = await world.enter(
      "omvandling", event_date="2021-03-01", from_party_id=world.anna, share_class_code="A", to_share_class_code="B", share_count=400
    )
    assert converted.ok
    data = await load_share_register_data(world.ctx)
    assert [(r["share_class_id"], r["range_start"], r["range_end"]) for r in data["replay"]["ranges"]] == [(class_b, 1, 400), (world.class_a, 401, 1000)]
    ((note),) = data["replay"]["annotations"]
    assert (note["kind"], note["range_start"], note["range_end"]) == ("pant", 1, 100)
    assert sorted(p["name"] for p in data["parties"].values()) == ["Anna", "Banken AB"]


class TestTheTwoPhasesOfTheRegister:
  async def test_takes_a_holding_carried_over_while_it_is_set_up_and_says_the_earlier_register_is_kept(self, world: World) -> None:
    preview = (await world.preview("ingaende", event_date="2026-01-01", to_party_id=world.anna, share_count=500)).preview
    expected = {"event_date": "2026-01-01", "occurred_on": None, "register_in_use": False, "range_start": 1, "range_end": 500, "total_shares_after": 500}
    assert expected.items() <= preview.items()
    assert "SHARE_REGISTER_KEEP_EARLIER_REGISTER" in preview["warning_codes"]

  async def test_refuses_a_carried_over_holding_once_the_register_is_in_use(self, world: World) -> None:
    await world.founded()
    await world.in_use()
    outcome = await world.preview("ingaende", event_date="2026-01-01", to_party_id=world.anna, share_count=10)
    assert outcome.code == "SHARE_REGISTER_SETUP_COMPLETE"

  async def test_dates_an_entry_the_day_it_is_made_once_the_register_is_in_use_and_keeps_the_day_of_the_event(self, world: World) -> None:
    await world.founded()
    await world.in_use()
    outcome = await world.enter("nyemission", event_date=LATER, to_party_id=world.anna, share_count=50)
    today = today_iso_stockholm()
    # Entry 2 is the register's own note of the completion.
    assert (outcome.data["event_number"], outcome.data["event_date"], outcome.data["occurred_on"]) == (3, today, LATER)
    row = (await world.rows("event_date, occurred_on"))[2]
    assert (row.event_date.isoformat(), row.occurred_on.isoformat()) == (today, LATER)
    assert "SHARE_REGISTER_DATED_ENTRY_DAY" in codes(outcome)

  async def test_previews_the_day_the_entry_will_carry_in_use_today_with_the_day_of_the_event_beside_it(self, world: World) -> None:
    await world.founded()
    await world.in_use()
    preview = (await world.preview("nyemission", occurred_on="2026-09-15", to_party_id=world.anna, share_count=50)).preview
    assert (preview["event_date"], preview["occurred_on"], preview["register_in_use"]) == (today_iso_stockholm(), "2026-09-15", True)
    # The day was given as the day of the event: nothing was moved, so nothing is explained.
    assert "SHARE_REGISTER_DATED_ENTRY_DAY" not in preview["warning_codes"]

  async def test_keeps_the_day_of_the_event_as_the_entrys_own_while_the_register_is_set_up(self, world: World) -> None:
    await world.founded()
    outcome = await world.enter("nyemission", event_date=LATER, to_party_id=world.anna, share_count=50)
    assert (outcome.data["event_date"], outcome.data["occurred_on"]) == (LATER, None)
    assert "setup_completed_at" not in outcome.data

  async def test_refuses_a_day_of_the_event_later_than_the_entrys_date(self, world: World) -> None:
    outcome = await world.preview("anteckning", event_date=LATER, occurred_on="2026-10-05", note="x")
    assert (outcome.code, outcome.message_sv) == ("BOLAGET_DATES_INVALID", "Händelsens dag kan inte vara senare än anteckningens datum.")

  async def test_says_before_the_write_that_an_entry_completes_the_setup_and_completes_it_once_the_entry_is_in(self, world: World) -> None:
    opening = {"to_party_id": world.anna, "share_count": 100, "completes_setup": True}
    preview = (await world.preview("ingaende", **opening)).preview
    assert preview["completes_setup"] is True
    assert "SHARE_REGISTER_SETUP_COMPLETES" in preview["warning_codes"]
    assert await world.rows("setup_completed_at", "share_register_settings") == []
    outcome = await world.enter("ingaende", **opening)
    assert outcome.data["event_number"] == 1
    assert outcome.data["setup_completed_at"]
    ((completed_at, completed_by),) = await world.rows("setup_completed_at, setup_completed_by", "share_register_settings")
    assert completed_at is not None
    assert completed_by == world.ctx.user_id
    assert await world.kinds() == ["ingaende", "anteckning"]

  async def test_keeps_the_entry_and_says_so_when_the_setup_could_not_be_completed(self, world: World) -> None:
    await refuse_writes(world.session, "share_register_settings")
    outcome = await world.enter("ingaende", to_party_id=world.anna, share_count=100, completes_setup=True)
    assert outcome.ok
    assert outcome.data["setup_completed_at"] is None
    assert codes(outcome)[-1] == "SHARE_REGISTER_SETUP_NOT_COMPLETED"
    assert await world.kinds() == ["ingaende"]

  async def test_refuses_to_complete_a_setup_with_an_entry_that_leaves_the_register_without_shares_and_one_already_complete(self, world: World) -> None:
    checked = {"note": "Kontrollerad", "completes_setup": True}
    assert (await world.preview("anteckning", **checked)).code == "SHARE_REGISTER_EMPTY"
    await world.founded()
    await world.in_use()
    again = await world.preview("anteckning", **checked)
    assert (again.code, again.message_sv) == ("SHARE_REGISTER_SETUP_COMPLETE", "Aktieboken är redan upplagd och i bruk.")

  async def test_completes_a_register_that_needs_no_further_entry_with_the_registers_own_note_and_no_other(self, world: World) -> None:
    await world.founded()
    preview = (await world.preview("anteckning", completes_setup=True)).preview
    assert (preview["kind"], preview["completes_setup"], preview["last_event_number"]) == ("anteckning", True, 1)
    assert "SHARE_REGISTER_SETUP_COMPLETES" in preview["warning_codes"]
    outcome = await world.enter("anteckning", completes_setup=True)
    _, note = await world.rows("id, note")
    assert note.note.startswith("Aktieboken är upplagd")
    assert outcome.data == {
      "share_register_event_id": str(note.id),
      "event_number": 2,
      "kind": "anteckning",
      "event_date": today_iso_stockholm(),
      "occurred_on": None,
      "range_start": None,
      "range_end": None,
      "share_class_id": None,
      "from_party_id": None,
      "to_party_id": None,
      "setup_completed_at": (await load_share_register_data(world.ctx))["setup_completed_at"],
    }

  async def test_refuses_a_note_that_only_completes_a_setup_somebody_else_has_just_completed(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.founded()
    await world.in_use()
    read = repository.register_settings
    reads: list[int] = []

    async def completed_after_the_first_read(session: AsyncSession, company_id: UUID) -> Any:
      reads.append(1)
      return None if len(reads) == 1 else await read(session, company_id)

    monkeypatch.setattr(repository, "register_settings", completed_after_the_first_read)
    outcome = await world.enter("anteckning", completes_setup=True)
    assert (outcome.code, outcome.message_sv) == ("SHARE_REGISTER_SETUP_COMPLETE", "Aktieboken är redan upplagd och i bruk.")

  async def test_still_asks_for_the_text_of_a_note_that_completes_nothing_and_of_a_rattelse(self, world: World) -> None:
    founding = await world.founded()
    note = await world.preview("anteckning")
    assert (note.code, note.message_sv) == ("VALIDATION_ERROR", "Skriv anteckningen.")
    fix = await world.preview("rattelse", corrects_event_id=founding, completes_setup=True)
    assert (fix.code, fix.message_sv) == ("VALIDATION_ERROR", "Ange varför anteckningen rättas.")

  async def test_leaves_the_register_as_it_was_when_the_completion_is_refused_because_it_has_moved_on(
    self, world: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await world.founded()
    read = repository.share_events
    reads: list[int] = []

    async def moves_on(session: AsyncSession, company_id: UUID) -> Any:
      reads.append(1)
      events = await read(session, company_id)
      return events if len(reads) == 1 else [*events, {**events[0], "id": UNKNOWN, "event_number": 2, "kind": "anteckning", "note": "Kontrollerad"}]

    monkeypatch.setattr(repository, "share_events", moves_on)
    outcome = await world.enter("anteckning", completes_setup=True)
    assert (outcome.code, outcome.details) == ("SHARE_REGISTER_STALE", {"last_event_number": 2})
    assert await world.rows("setup_completed_at", "share_register_settings") == []
    assert await world.kinds() == ["bildande"]

  async def test_says_of_an_opening_holding_that_it_carries_the_share_numbers_of_the_earlier_register(self, world: World) -> None:
    preview = (await world.preview("ingaende", to_party_id=world.anna, range_start=201, range_end=300)).preview
    assert (preview["range_start"], preview["range_end"]) == (201, 300)
    at = preview["warning_codes"].index("SHARE_REGISTER_KEEP_EARLIER_REGISTER")
    assert "med de aktienummer som står där" in preview["warnings"][at]

  async def test_says_of_taken_share_numbers_that_an_entry_that_holds_them_by_mistake_is_voided_first(self, world: World) -> None:
    await world.founded()
    outcome = await world.preview("ingaende", to_party_id=world.anna, range_start=50, range_end=150)
    assert outcome.code == "SHARE_REGISTER_RANGE_TAKEN"
    assert "50-100 finns redan i aktieboken" in (outcome.message_sv or "")
    assert "rättas den först" in (outcome.message_sv or "")


class TestCompleteShareRegisterSetup:
  async def test_previews_what_the_register_holds_and_saves_nothing(self, world: World) -> None:
    await world.founded()
    await world.capital(25_000, 100)
    preview = (await complete_share_register_setup(world.ctx, {}, dry_run=True)).preview
    expected = {"total_shares": 100, "holders": 1, "last_event_number": 1, "already_completed_at": None, "warnings": []}
    assert expected.items() <= preview.items()
    assert await world.rows("setup_completed_at", "share_register_settings") == []

  async def test_warns_in_the_preview_when_the_register_and_the_company_details_disagree_on_the_number_of_shares(self, world: World) -> None:
    await world.founded()
    await world.capital(25_000, 500)
    (warning,) = (await complete_share_register_setup(world.ctx, {}, dry_run=True)).preview["warnings"]
    assert "100 aktier men företagsuppgifterna anger 500" in warning

  async def test_refuses_an_empty_register_and_a_register_that_has_moved_on(self, world: World) -> None:
    assert (await complete_share_register_setup(world.ctx, {}, dry_run=False)).code == "SHARE_REGISTER_EMPTY"
    await world.founded()
    assert (await complete_share_register_setup(world.ctx, {"expected_last_event_number": 0}, dry_run=False)).code == "SHARE_REGISTER_STALE"
    assert await world.rows("setup_completed_at", "share_register_settings") == []

  async def test_completes_once_a_second_call_answers_the_first_ones_moment_and_writes_nothing(self, world: World) -> None:
    await world.founded()
    first = (await complete_share_register_setup(world.ctx, {"expected_last_event_number": 1}, dry_run=False)).data
    assert (first["total_shares"], first["holders"], first["completed_now"]) == (100, 1, True)
    second = (await complete_share_register_setup(world.ctx, {}, dry_run=False)).data
    assert second == {**first, "completed_now": False}
    assert await world.kinds() == ["bildande", "anteckning"]

  async def test_is_the_owners_or_an_administrators_and_not_for_an_avstamningsbolag(self, world: World) -> None:
    await world.founded()
    assert (await complete_share_register_setup(await world.member("member"), {}, dry_run=True)).code == "FORBIDDEN"
    assert (await complete_share_register_setup(await world.member("admin"), {}, dry_run=True)).ok
    await set_avstamningsbolag(world.ctx, True)
    assert (await complete_share_register_setup(world.ctx, {}, dry_run=False)).code == "SHARE_REGISTER_AVSTAMNINGSBOLAG"


class TestReadingTheRegister:
  async def test_answers_the_holdings_of_the_day_and_reconciles_the_register_as_it_stands_today(self, world: World) -> None:
    await world.founded()
    await world.enter("nyemission", event_date=LATER, to_party_id=world.bo, share_count=50)
    await world.capital(25_000, 150)
    data = await load_share_register_data(world.ctx, "2026-01-01")
    assert (data["as_of"], data["summary"]["total_shares"], len(data["events"])) == ("2026-01-01", 100, 2)
    assert set(data["parties"]) == {world.anna, world.bo}
    assert (data["reconciliation"]["status"], data["reconciliation"]["register_shares"]) == ("match", 150)
    assert (await load_share_register_data(world.ctx))["summary"]["total_shares"] == 150
    assert await load_share_capital_reconciliation(world.session, world.company_id) == data["reconciliation"]


class TestShareClasses:
  async def test_adds_a_class_once_and_warns_of_more_than_ten_times_the_votes(self, world: World) -> None:
    b = {"code": " B ", "name": " Preferens ", "votes_per_share": 11, "forbehall_text": "  "}
    preview = await create_share_class(world.ctx, b, dry_run=True)
    assert preview.preview["code"] == "B"
    assert "högst tio gånger" in preview.preview["warnings"][0]
    created = await create_share_class(world.ctx, b)
    assert (created.data["code"], created.data["name"], created.data["forbehall_text"], created.data["forbehall_hembud"]) == ("B", "Preferens", None, False)
    assert codes(created) == ["SHARE_CLASS_VOTES_RATIO"]
    assert (await create_share_class(world.ctx, {"code": "b", "votes_per_share": 1})).code == "SHARE_CLASS_DUPLICATE"
    assert (await create_share_class(world.ctx, {"code": "C", "votes_per_share": 10})).warnings[0]["code"] == "SHARE_CLASS_VOTES_RATIO"

  async def test_answers_a_duplicate_the_database_finds(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def none_yet(*_args: Any) -> list[Any]:
      return []

    monkeypatch.setattr(repository, "share_classes", none_yet)
    assert (await create_share_class(world.ctx, {"code": "A", "votes_per_share": 1})).code == "SHARE_CLASS_DUPLICATE"

  async def test_changes_only_the_fields_sent(self, world: World) -> None:
    patch = {"name": " Stam ", "votes_per_share": 10}
    preview = (await update_share_class(world.ctx, world.class_a, patch, dry_run=True)).preview
    assert preview == {"share_class_id": world.class_a, "code": "A", "changes": {"name": "Stam", "votes_per_share": 10}, "warnings": []}
    changed = (await update_share_class(world.ctx, world.class_a, patch, dry_run=False)).data
    assert (changed["name"], changed["votes_per_share"], changed["forbehall_hembud"]) == ("Stam", 10, True)
    assert (await update_share_class(world.ctx, world.class_a, {}, dry_run=False)).data == changed
    assert (await update_share_class(world.ctx, UNKNOWN, patch, dry_run=False)).code == "SHARE_CLASS_NOT_FOUND"

  async def test_refuses_a_signed_in_member_a_share_class_and_the_avstamningsbolag_switch_and_takes_them_from_an_admin(self, world: World) -> None:
    """The admin-only half of the write policies of share_classes and share_register_settings."""
    member, admin = await world.member("member"), await world.member("admin")
    new = {"code": "B", "votes_per_share": 1}
    async with as_user(world.session, member.user_id, world.company_id):
      assert (await create_share_class(member, new)).code == "FORBIDDEN"
      assert (await update_share_class(member, world.class_a, {"votes_per_share": 10}, dry_run=False)).code == "FORBIDDEN"
      with pytest.raises(PermissionError):
        await set_avstamningsbolag(member, True)
    assert len(await world.rows("id", "share_classes")) == 1
    async with as_user(world.session, admin.user_id, world.company_id):
      assert (await create_share_class(admin, new)).ok
      assert (await update_share_class(admin, world.class_a, {"votes_per_share": 10}, dry_run=False)).ok
      await set_avstamningsbolag(admin, True)
    # Without a session user (an API key, an approved proposal) the write passes, as the service role's did.
    assert (await create_share_class(member, {"code": "C", "votes_per_share": 1})).ok
