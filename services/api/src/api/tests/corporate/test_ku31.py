"""Port of src/lib/bolaget/capital/__tests__/ku31.test.ts (11): who is reported, what blocks the file, and the file itself.

Accounted mocked the tables; here the dividends, their split, the answers and the specification numbers are real rows, and so is the
admin check. The aktiebok and the people (corporate.api.04/05) answer what the TS mocks did.

The capital view (src/lib/bolaget/capital/view.ts, no test of its own) reads the same rows and is pinned here too."""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext
from api.corporate import people, share_register
from api.corporate.capital import ku31, repository
from api.corporate.capital.ku31 import generate_ku31_file, load_ku31_settings, load_ku31_status, save_ku31_settings, split_name
from api.corporate.capital.ku31_xml import luhn_valid
from api.corporate.capital.view import load_capital_view
from api.models.platform import Ku31SpecificationNumber
from api.tests.fixtures.pg import insert_company_member, insert_user, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def _with_check(nine: str) -> str:
  return next(f"{nine}{d}" for d in range(10) if luhn_valid(f"{nine}{d}"))


def _pnr(nine: str) -> str:
  ten = _with_check(nine)
  return f"19{ten[:6]}-{ten[6:]}"


ORG = _with_check("556000000")
ANSWERED = {"famansforetag": True, "contact_name": "Anna Ek", "contact_phone": "0701234567", "contact_email": "anna@exempel.se"}
PEOPLE = {
  "anna": ("Anna Ek", "person", "XXXXXXXX-1231"),
  "bo": ("Bo Ek", "person", "XXXXXXXX-2342"),
  "cia": ("Cia Berg", "person", "XXXXXXXX-3453"),
  "dodsbo": ("Dödsboet efter Dan Ek", "person", "XXXXXXXX-4564"),
  "bolag": ("Holding AB", "company", None),
}


class World:
  def __init__(self, ctx: OperationContext, ids: dict[str, str]) -> None:
    self.ctx, self.ids = ctx, ids
    self.session = ctx.session
    self.parties = {
      ids[key]: {
        "party_id": ids[key],
        "name": name,
        "kind": kind,
        "org_number": ORG if kind == "company" else None,
        "personnummer_masked": masked,
        "address": None,
      }
      for key, (name, kind, masked) in PEOPLE.items()
    }
    self.personnummer: dict[str, str] = {}
    self.decrypted = 0
    self.register_day: str | None = None

  async def dividend(self, split: dict[str, Any], *, payment_date: str = "2026-05-15", status: str = "paid") -> None:
    """A dividend decided, split and taken to `status`, as the register's guards let it."""
    dividend_id = await repository.insert_dividend(
      self.session,
      self.ctx.company_id,
      decided_on=date(2025, 5, 1),
      decided_by="arsstamma",
      total_amount=sum(Decimal(str(amount)) for amount in split.values()),
      record_date=date(2025, 5, 1),
      record_date_basis="decision_date",
      payment_date=date.fromisoformat(payment_date),
    )
    rows = [{"party_id": UUID(self.ids[key]), "share_count": 1, "amount": Decimal(str(amount)), "by_class": []} for key, amount in split.items()]
    await repository.insert_distributions(self.session, self.ctx.company_id, dividend_id, rows)
    if status != "decided":
      await repository.update_dividend(self.session, self.ctx.company_id, dividend_id, status="booked", source_account="2098")
    if status == "paid":
      await repository.update_dividend(self.session, self.ctx.company_id, dividend_id, status="paid", paid_on=date.fromisoformat(payment_date))

  async def answered(self) -> None:
    assert (await save_ku31_settings(self.ctx, 2026, ANSWERED)).ok

  async def numbers(self) -> dict[str, int]:
    return await repository.specification_numbers(self.session, Ku31SpecificationNumber, self.ctx.company_id, 2026)


@pytest_asyncio.fixture
async def world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> World:
  seeded = await seed_company(session)
  await session.execute(text("UPDATE companies SET name = 'Exempel AB', org_number = :o WHERE id = :c"), {"o": ORG, "c": seeded.company_id})
  insert = "INSERT INTO parties (company_id, user_id, display_name, kind) VALUES (:c, :u, :n, :k) RETURNING id"
  ids = {key: str(await scalar(session, insert, c=seeded.company_id, u=seeded.user_id, n=name, k=kind)) for key, (name, kind, _) in PEOPLE.items()}
  ctx = OperationContext(session=session, company_id=seeded.company_id, user_id=seeded.user_id, log=structlog.get_logger())
  world = World(ctx, ids)

  async def load_share_register_data(_ctx: Any, as_of: str | None = None) -> Any:
    world.register_day = as_of
    return {"summary": {"holders": [{"party_id": ids["anna"], "votes": Decimal(600)}, {"party_id": ids["bo"], "votes": Decimal(400)}]}}

  async def load_register_parties(_session: Any, _company_id: UUID, party_ids: Sequence[str]) -> dict[str, Any]:
    return {i: world.parties[i] for i in party_ids}

  async def load_full_personnummer(_session: Any, _company_id: UUID, party_ids: Sequence[str]) -> dict[str, str]:
    world.decrypted += 1
    return {i: world.personnummer[i] for i in party_ids if i in world.personnummer}

  monkeypatch.setattr(share_register, "load_share_register_data", load_share_register_data)
  monkeypatch.setattr(people, "load_register_parties", load_register_parties)
  monkeypatch.setattr(people, "load_full_personnummer", load_full_personnummer)
  monkeypatch.setattr(ku31, "today_iso_stockholm", lambda: "2027-01-10")
  return world


def codes(status: dict[str, Any]) -> list[str]:
  return [b["code"] for b in status["blockers"]]


@pytest.mark.asyncio
class TestLoadKu31Status:
  async def test_one_owner_ready_the_amount_summed_over_the_year_and_ore_dropped_for_field_574(self, world: World) -> None:
    await world.dividend({"anna": 60_000.75})
    await world.dividend({"anna": 1_000.5}, payment_date="2026-12-20")
    await world.dividend({"anna": 7}, payment_date="2025-05-15")
    await world.answered()
    status = await load_ku31_status(world.ctx, 2026)
    assert status["recipients"] == [
      {
        "party_id": world.ids["anna"],
        "name": "Anna Ek",
        "kind": "person",
        "identity": "XXXXXXXX-1231",
        "amount": Decimal("61001.25"),
        "reported_amount": 61_001,
        "reported": True,
        "reason": None,
      }
    ]
    assert len(status["dividends"]) == 2
    assert status["deadline"] == "2027-01-31"
    assert status["famansforetag_derivation"]["derived"] is True
    assert world.register_day == "2026-12-31"
    assert (status["blockers"], status["ready"]) == ([], True)

  async def test_reads_the_aktiebok_as_of_today_while_the_year_runs(self, world: World) -> None:
    await load_ku31_status(world.ctx, 2027)
    assert world.register_day == "2027-01-10"

  async def test_leaves_out_a_swedish_legal_person_and_keeps_a_dodsbo(self, world: World) -> None:
    await world.dividend({"bolag": 50_000, "dodsbo": 50_000})
    await world.answered()
    status = await load_ku31_status(world.ctx, 2026)
    assert [(r["name"], r["reported"], r["reason"], r["identity"]) for r in status["recipients"]] == [
      ("Dödsboet efter Dan Ek", True, None, "XXXXXXXX-4564"),
      ("Holding AB", False, "legal_person", ORG),
    ]
    assert status["ready"] is True

  async def test_blocks_on_a_recipient_without_personnummer_pointing_to_the_person_form(self, world: World) -> None:
    await world.dividend({"anna": 50_000, "bo": 50_000})
    await world.answered()
    world.parties[world.ids["bo"]]["personnummer_masked"] = None
    status = await load_ku31_status(world.ctx, 2026)
    assert status["ready"] is False
    assert status["blockers"] == [
      {
        "code": "KU31_PERSONNUMMER_MISSING",
        "party_id": world.ids["bo"],
        "message_sv": "Bo Ek saknar personnummer. Lägg till det under Bolaget, Aktiebok (personens uppgifter) och skapa filen igen.",
      }
    ]

  async def test_blocks_until_the_famansforetag_question_and_the_contact_are_answered_and_counts_dividends_only_decided(self, world: World) -> None:
    await world.dividend({"anna": 1})
    await world.dividend({"bo": 1}, status="decided")
    status = await load_ku31_status(world.ctx, 2026)
    assert codes(status) == ["KU31_FAMANS_UNANSWERED", "KU31_CONTACT_MISSING"]
    assert status["unbooked_dividends"] == 1
    assert [r["name"] for r in status["recipients"]] == ["Anna Ek"]

  async def test_says_the_file_is_for_inkomstar_2026_only(self, world: World) -> None:
    await world.dividend({"anna": 1}, payment_date="2025-05-15")
    status = await load_ku31_status(world.ctx, 2025)
    assert status["file_supported"] is False
    assert codes(status)[0] == "KU31_SCHEMA_YEAR"

  async def test_blocks_without_a_recipient_or_the_companys_own_number(self, world: World) -> None:
    await world.session.execute(text("UPDATE companies SET org_number = NULL WHERE id = :c"), {"c": world.ctx.company_id})
    await world.answered()
    assert codes(await load_ku31_status(world.ctx, 2026)) == ["KU31_NO_RECIPIENTS", "KU31_PAYER_ORG_NUMBER"]


@pytest.mark.asyncio
class TestGenerateKu31File:
  async def test_three_owners_one_ku31_each_with_full_personnummer_numbered_stamped_as_generated(self, world: World) -> None:
    await world.dividend({"anna": 60_000, "bo": 30_000, "cia": 10_000})
    await world.answered()
    world.personnummer = {world.ids["anna"]: _pnr("800101123"), world.ids["bo"]: _pnr("750615234"), world.ids["cia"]: _pnr("900203345")}
    outcome = await generate_ku31_file(world.ctx, 2026)
    assert outcome.ok
    assert (outcome.data["recipients"], outcome.data["total_reported"]) == (3, 100_000)
    assert outcome.data["filename"] == f"KU31_2026_{ORG}.xml"
    xml = outcome.data["xml"]
    assert xml.count("<ku:KU31>") == 3
    assert f'<ku:Inkomsttagare faltkod="215">{_pnr("800101123").replace("-", "")}</ku:Inkomsttagare>' in xml
    assert '<ku:Delagare faltkod="061">1</ku:Delagare>' in xml
    assert '<ku:Fornamn faltkod="216">Anna</ku:Fornamn>' in xml
    assert '<ku:VPNamn faltkod="571">Aktier i Exempel AB</ku:VPNamn>' in xml
    assert "<ku:Programnamn>Accounted</ku:Programnamn>" in xml
    assert await world.numbers() == {world.ids["anna"]: 1, world.ids["bo"]: 2, world.ids["cia"]: 3}
    stamped = await scalar(world.session, "SELECT last_generated_by FROM ku31_filings WHERE company_id = :c", c=world.ctx.company_id)
    assert stamped == world.ctx.user_id
    assert (await load_ku31_status(world.ctx, 2026))["last_generated_at"] is not None

  async def test_a_recipient_keeps_the_number_and_a_new_one_gets_the_next(self, world: World) -> None:
    await world.dividend({"anna": 10, "bo": 20})
    await world.answered()
    world.personnummer = {world.ids["anna"]: _pnr("800101123"), world.ids["bo"]: _pnr("750615234")}
    assert await repository.insert_specification_number(world.session, Ku31SpecificationNumber, world.ctx.company_id, 2026, world.ids["anna"], 7)
    assert not await repository.insert_specification_number(world.session, Ku31SpecificationNumber, world.ctx.company_id, 2026, world.ids["bo"], 7)
    for _ in range(2):
      assert (await generate_ku31_file(world.ctx, 2026)).ok
      assert await world.numbers() == {world.ids["anna"]: 7, world.ids["bo"]: 8}

  async def test_an_estate_and_a_company_the_estate_is_reported_the_company_is_not(self, world: World) -> None:
    await world.dividend({"bolag": 70_000, "dodsbo": 30_000})
    await world.answered()
    world.personnummer = {world.ids["dodsbo"]: _pnr("400101456")}
    outcome = await generate_ku31_file(world.ctx, 2026)
    assert outcome.ok
    assert outcome.data["recipients"] == 1
    assert f"{ORG[2:]}</ku:Inkomsttagare>" not in outcome.data["xml"]
    assert '<ku:UtbetaldUtdelning faltkod="574">30000</ku:UtbetaldUtdelning>' in outcome.data["xml"]

  async def test_refuses_while_a_recipient_misses_a_personnummer_and_never_decrypts_anything(self, world: World) -> None:
    await world.dividend({"bo": 50_000})
    await world.answered()
    world.parties[world.ids["bo"]]["personnummer_masked"] = None
    outcome = await generate_ku31_file(world.ctx, 2026)
    assert (outcome.ok, outcome.code) == (False, "KU31_NOT_READY")
    assert [b["code"] for b in outcome.details["blockers"]] == ["KU31_PERSONNUMMER_MISSING"]
    assert world.decrypted == 0

  async def test_refuses_a_personnummer_that_does_not_read_or_is_not_valid_without_naming_it(self, world: World) -> None:
    await world.dividend({"bo": 50_000})
    await world.answered()
    outcome = await generate_ku31_file(world.ctx, 2026)
    assert (outcome.code, outcome.message_sv) == (
      "KU31_NOT_READY",
      "Bo Ek saknar ett läsbart personnummer. Ange det igen under Bolaget, Aktiebok.",
    )
    world.personnummer = {world.ids["bo"]: "19800101-0000"}
    outcome = await generate_ku31_file(world.ctx, 2026)
    assert outcome.details == {"blockers": [{"code": "KU31_IDENTITY_INVALID", "field": "215", "specification_number": 1}]}
    assert outcome.message_sv == "Personnumret är ogiltigt."

  async def test_is_for_an_owner_or_administrator_only(self, world: World) -> None:
    await world.dividend({"anna": 1})
    await world.answered()
    member = await insert_user(world.session)
    await insert_company_member(world.session, world.ctx.company_id, member, "member")
    world.ctx = OperationContext(session=world.session, company_id=world.ctx.company_id, user_id=member, log=world.ctx.log)
    outcome = await generate_ku31_file(world.ctx, 2026)
    assert (outcome.ok, outcome.code) == (False, "FORBIDDEN")
    assert world.decrypted == 0


@pytest.mark.asyncio
class TestSaveKu31Settings:
  async def test_stores_the_confirmed_answer_with_what_the_aktiebok_suggested(self, world: World) -> None:
    outcome = await save_ku31_settings(world.ctx, 2026, {"famansforetag": False, "contact_name": " Anna Ek ", "contact_email": ""})
    assert outcome.ok
    confirmed_at = outcome.data.pop("famansforetag_confirmed_at")
    assert confirmed_at is not None
    assert outcome.data == {
      "famansforetag": False,
      "famansforetag_derived": True,
      "contact_name": "Anna Ek",
      "contact_phone": None,
      "contact_email": None,
      "last_generated_at": None,
    }
    confirmed_by = await scalar(world.session, "SELECT famansforetag_confirmed_by FROM ku31_filings WHERE company_id = :c", c=world.ctx.company_id)
    assert confirmed_by == world.ctx.user_id

  async def test_a_field_not_sent_keeps_its_value_and_a_withdrawn_answer_its_suggestion(self, world: World) -> None:
    await world.answered()
    assert (await save_ku31_settings(world.ctx, 2026, {})).data["contact_name"] == "Anna Ek"
    await save_ku31_settings(world.ctx, 2026, {"famansforetag": None, "contact_phone": None})
    settings = await load_ku31_settings(world.ctx, 2026)
    assert settings is not None
    assert (settings["famansforetag"], settings["famansforetag_confirmed_at"], settings["famansforetag_derived"]) == (None, None, True)
    assert (settings["contact_name"], settings["contact_phone"]) == ("Anna Ek", None)


def test_split_name_takes_the_last_word_as_surname() -> None:
  assert split_name("Anna Maria Ek") == ("Anna Maria", "Ek")
  assert split_name("Ek") == (None, None)


@pytest.mark.asyncio
async def test_the_capital_view_names_every_holder_with_a_masked_identity_and_qualified_ids(world: World) -> None:
  await world.dividend({"anna": 60, "bolag": 40}, status="decided")
  day, anna = date(2026, 3, 1), UUID(world.ids["anna"])
  insert = repository.insert_contribution
  contribution_id = await insert(world.session, world.ctx.company_id, party_id=anna, kind="contribution", promised_on=day, amount=500, conditional=True)
  change_id = await repository.insert_capital_change(
    world.session,
    world.ctx.company_id,
    kind="nyemission",
    decided_on=day,
    decided_by="extra_stamma",
    share_count=10,
    share_capital_amount=1000,
    price_per_share=100,
    allotments=[{"party_id": str(anna), "share_count": 6, "amount": 600}, {"name": "Ny Ägare", "share_count": 4}],
  )
  view = await load_capital_view(world.ctx)
  [dividend], [contribution], [change] = view["dividends"], view["contributions"], view["capital_changes"]
  holders = sorted(dividend["holders"], key=lambda h: h["name"])
  assert "id" not in dividend
  assert (dividend["status"], dividend["decided_on"], dividend["total_amount"]) == ("decided", "2025-05-01", 100)
  assert [(h["name"], h["kind"], h["identity"], h["has_personnummer"], h["amount"]) for h in holders] == [
    ("Anna Ek", "person", "XXXXXXXX-1231", True, 60),
    ("Holding AB", "company", ORG, None, 40),
  ]
  assert (contribution["shareholder_contribution_id"], contribution["kind"], contribution["holder_kind"]) == (contribution_id, "contribution", "person")
  assert (contribution["name"], contribution["amount"], contribution["conditional"]) == ("Anna Ek", 500, True)
  assert (change["capital_change_id"], change["kind_label"]) == (change_id, "Nyemission")
  assert [(a["party_id"], a["name"], a["share_count"], a["amount"]) for a in change["allotments"]] == [
    (str(anna), "Anna Ek", 6, 600),
    (None, "Ny Ägare", 4, None),
  ]
