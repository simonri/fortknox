"""Port of src/lib/bolaget/__tests__/people.test.ts (18), on real rows where the TS mocked the tables. Below it, what the TS left out: how a
reference finds or registers its party, and the identity and address kept in party_person_private."""

from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext
from api.corporate import people, repository
from api.corporate.types import RegisterParty
from api.settings import settings
from api.tests.bookkeeping.conftest import answers
from api.tests.fixtures.pg import as_user, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ORG = "5560000001"
ANNAS_NUMBER = "19800101-1231"


def party(**fields: Any) -> RegisterParty:
  blank = dict.fromkeys(("org_number", "personnummer_masked", "foreign_id_masked", "birth_date", "address", "email"))
  row: Any = {**blank, "party_id": "p1", "name": "Namn", "kind": "person", **fields}
  return row  # type: ignore[no-any-return]


def test_mask_foreign_id_shows_the_last_four_characters_of_a_foreign_identity_number_and_one_of_a_short_one() -> None:
  assert people.mask_foreign_id("DE123456789") == "XXXXXXX6789"
  assert people.mask_foreign_id(" AB12 ") == "XXX2"


class TestIdentityText:
  """ABL 5:5 p. 2."""

  def test_prints_a_company_by_its_organisationsnummer(self) -> None:
    assert people.identity_text(party(kind="company", org_number=ORG)) == "556000-0001"

  def test_prints_a_person_by_personnummer_full_for_an_owner_or_admin_else_masked(self) -> None:
    anna = party(personnummer_masked="XXXXXXXX-1234")
    assert people.identity_text(anna) == "XXXXXXXX-1234"
    assert people.identity_text(anna, {"p1": "19800101-1234"}) == "19800101-1234"

  def test_prints_the_other_identity_number_of_a_holder_with_neither_a_personnummer_nor_an_organisationsnummer(self) -> None:
    hans = party(foreign_id_masked="XXXXXXX6789", birth_date="1970-05-05")
    assert people.identity_text(hans) == "XXXXXXX6789"
    assert people.identity_text(hans, {"p1": "DE123456789"}) == "DE123456789"
    assert people.identity_text(party(kind="company", foreign_id_masked="XXXXX4321"), {"p1": "HRB 54321"}) == "HRB 54321"

  def test_falls_back_to_a_birth_date_only_when_no_number_is_on_file(self) -> None:
    assert people.identity_text(party(birth_date="1970-05-05")) == "1970-05-05"
    assert people.identity_text(party(kind="company", birth_date="1970-05-05")) == ""


def named(**names: str) -> list[dict[str, str]]:
  return [{"id": id_, "display_name": name} for id_, name in names.items()]


def matched(register: list[dict[str, str]], name: str) -> str | None:
  match = people.match_register_person(register, name)
  return match["id"] if match else None


class TestMatchRegisterPerson:
  BOARD = named(karl="Lindqvist, Karl Erik", olof="Berg Holm, Nils Olof", maja="Sjöberg, Maja Linnea")

  def test_reads_a_name_as_its_words_whatever_the_order_and_the_commas(self) -> None:
    assert people.person_name_words("Lindqvist, Karl Erik") == ["erik", "karl", "lindqvist"]

  def test_finds_the_board_member_the_registry_wrote_surname_first(self) -> None:
    assert matched(self.BOARD, "Karl Erik Lindqvist") == "karl"
    assert matched(self.BOARD, "lindqvist, karl erik") == "karl"

  def test_finds_the_person_by_the_given_name_in_use_when_at_least_two_words_agree(self) -> None:
    assert matched(self.BOARD, "Karl Lindqvist") == "karl"
    assert matched(self.BOARD, "Olof Berg Holm") == "olof"

  def test_never_matches_on_one_word_and_never_picks_between_two_people_a_name_could_mean(self) -> None:
    assert matched(self.BOARD, "Karl") is None
    assert matched(self.BOARD, "Bo Ek") is None
    assert matched([*self.BOARD, *named(son="Lindqvist, Karl Johan")], "Karl Lindqvist") is None

  def test_prefers_the_same_name_over_a_name_that_only_shares_words(self) -> None:
    assert matched(named(short="Anna Ek", long="Ek, Anna Maria"), "anna ek") == "short"

  def test_counts_a_word_that_stands_twice_as_two_words(self) -> None:
    assert people.person_name_words("Anna Anna") == ["anna", "anna"]
    # One typed word never names "Anna Anna".
    assert matched(named(twice="Anna Anna"), "Anna") is None
    # A reordered name still finds its one person beside a namesake with a repeated word.
    two = named(plain="Ek, Anna", twice="Ek, Anna Anna")
    assert (matched(two, "Anna Ek"), matched(two, "Anna Anna Ek")) == ("plain", "twice")


class Registers:
  """A company of the test's own, with the parties a test asks for."""

  def __init__(self, session: AsyncSession, ctx: OperationContext) -> None:
    self.session, self.ctx = session, ctx

  async def party(self, name: str, kind: str = "person", *, org_number: str | None = None, origin: str = "bolaget", company_id: UUID | None = None) -> str:
    sql = """INSERT INTO parties (company_id, user_id, display_name, kind, org_number, origin) VALUES (:c, :u, :n, :k, :o, :origin) RETURNING id"""
    values = {"c": company_id or self.ctx.company_id, "u": self.ctx.user_id, "n": name, "k": kind, "o": org_number, "origin": origin}
    return str(await scalar(self.session, sql, **values))

  async def stored(self, party_id: str) -> tuple[Any, ...]:
    return tuple((await self.session.execute(text("SELECT display_name, org_number FROM parties WHERE id = :i"), {"i": UUID(party_id)})).one())

  async def hold(self, party_id: str) -> None:
    """The aktiebok names the party."""
    share_class = await scalar(self.session, "INSERT INTO share_classes (company_id, code) VALUES (:c, 'A') RETURNING id", c=self.ctx.company_id)
    sql = """INSERT INTO share_register_events (company_id, event_date, kind, share_class_id, to_party_id, range_start, range_end, created_by)
      VALUES (:c, '2026-01-01', 'bildande', :s, :p, 1, 100, :u)"""
    await self.session.execute(text(sql), {"c": self.ctx.company_id, "s": share_class, "p": UUID(party_id), "u": self.ctx.user_id})


@pytest_asyncio.fixture
async def registers(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Registers:
  monkeypatch.setattr(settings, "BANKID_ENCRYPTION_KEY", "ab" * 32)
  seeded = await seed_company(session)
  return Registers(session, OperationContext(session=session, company_id=seeded.company_id, user_id=seeded.user_id, log=structlog.get_logger()))


@pytest.mark.asyncio
class TestRenameRegisterParty:
  async def test_renames_a_party_of_the_company_as_the_signed_in_person(self, registers: Registers) -> None:
    holder = await registers.party(ORG, "company", org_number=ORG)
    await registers.hold(holder)
    async with as_user(registers.session, registers.ctx.user_id, registers.ctx.company_id):
      outcome = await people.rename_register_party(registers.ctx, holder, {"name": " Ek Holding AB "})
    assert outcome.ok
    assert outcome.data == {"party_id": holder, "name": "Ek Holding AB", "org_number": ORG, "changed": True}
    assert await registers.stored(holder) == ("Ek Holding AB", ORG)
    # ABL 5:9: the aktiebok says what the name was.
    sql = "SELECT note, created_by FROM share_register_events WHERE company_id = :c AND kind = 'anteckning'"
    note = (await registers.session.execute(text(sql), {"c": registers.ctx.company_id})).one()
    assert tuple(note) == (f"Ek Holding AB: namnet ändrat från {ORG} till Ek Holding AB.", registers.ctx.user_id)

  async def test_writes_nothing_when_nothing_changes(self, registers: Registers, monkeypatch: pytest.MonkeyPatch) -> None:
    holder = await registers.party(ORG, "company", org_number=ORG)
    written = answers(monkeypatch, repository, "update_party")
    outcome = await people.rename_register_party(registers.ctx, holder, {"name": ORG, "org_number": "556000-0001"})
    assert (outcome.ok, outcome.data["changed"], written) == (True, False, [])

  async def test_refuses_an_empty_name_an_invalid_organisationsnummer_and_a_party_of_another_company(self, registers: Registers) -> None:
    holder = await registers.party(ORG, "company", org_number=ORG)
    stranger = await registers.party("X AB", "company", company_id=(await seed_company(registers.session)).company_id)

    async def refusal(party_id: str, **input_: Any) -> str | None:
      return (await people.rename_register_party(registers.ctx, party_id, input_)).code

    assert await refusal(holder, name="  ") == "BOLAGET_PARTY_INVALID"
    assert await refusal(holder, org_number="1234") == "BOLAGET_PARTY_INVALID"
    for unknown in (stranger, "not-an-id"):
      assert await refusal(unknown, name="X") == "BOLAGET_PARTY_NOT_FOUND"
    assert await registers.stored(holder) == (ORG, ORG)

  async def test_never_takes_a_personnummer_as_a_persons_organisationsnummer(self, registers: Registers) -> None:
    anna = await registers.party("Anna Ek")
    assert (await people.rename_register_party(registers.ctx, anna, {"org_number": "19800101-1234"})).code == "BOLAGET_PERSONNUMMER_IN_APP_ONLY"
    company_number = await people.rename_register_party(registers.ctx, anna, {"org_number": ORG})
    assert company_number.message_sv == "En person har inget organisationsnummer. Ange personnumret i fältet för personnummer."

  async def test_says_that_the_organisationsnummer_is_on_another_party_before_anything_is_written(
    self, registers: Registers, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    holder = await registers.party("Ek AB", "company")
    await registers.party("Annan AB", "company", org_number=ORG)
    written = answers(monkeypatch, repository, "update_party")
    outcome = await people.rename_register_party(registers.ctx, holder, {"org_number": "556000-0001"}, dry_run=True)
    assert (outcome.code, written) == ("BOLAGET_PARTY_INVALID", [])
    assert "finns redan" in (outcome.message_sv or "")

  async def test_says_the_same_when_another_party_takes_the_number_between_the_check_and_the_write(
    self, registers: Registers, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    holder = await registers.party("Ek AB", "company")
    await registers.party("Annan AB", "company", org_number=ORG)
    answers(monkeypatch, repository, "org_number_on_another_party", False)
    outcome = await people.rename_register_party(registers.ctx, holder, {"org_number": "556000-0001"})
    assert outcome.code == "BOLAGET_PARTY_INVALID"
    assert "finns redan" in (outcome.message_sv or "")
    # The caller's transaction is still usable.
    assert await registers.stored(holder) == ("Ek AB", None)

  async def test_checks_everything_and_writes_nothing_on_a_dry_run(self, registers: Registers) -> None:
    holder = await registers.party(ORG, "company", org_number=ORG)
    outcome = await people.rename_register_party(registers.ctx, holder, {"name": "Ek Holding AB"}, dry_run=True)
    assert outcome.ok
    assert outcome.data == {"party_id": holder, "name": "Ek Holding AB", "org_number": ORG, "changed": True}
    assert (await people.rename_register_party(registers.ctx, holder, {"name": " "}, dry_run=True)).code == "BOLAGET_PARTY_INVALID"
    assert await registers.stored(holder) == (ORG, ORG)

  async def test_a_null_organisationsnummer_removes_it(self, registers: Registers) -> None:
    """Not in the TS suite."""
    holder = await registers.party("Ek AB", "company", org_number=ORG)
    assert (await people.rename_register_party(registers.ctx, holder, {"org_number": None})).ok
    assert await registers.stored(holder) == ("Ek AB", None)


@pytest.mark.asyncio
class TestEnsureRegisterParty:
  async def test_a_name_finds_the_register_person_never_a_customer_of_the_same_name(self, registers: Registers) -> None:
    karl = await registers.party("Lindqvist, Karl Erik")
    await registers.party("Bo Ek", origin="manual")
    assert await people.ensure_register_party(registers.ctx, {"name": "Karl Lindqvist"}) == karl
    found = await people.find_register_person_by_name(registers.session, registers.ctx.company_id, "Karl Lindqvist")
    assert found == {"party_id": karl, "name": "Lindqvist, Karl Erik"}
    bo = await people.ensure_register_party(registers.ctx, {"name": " Bo Ek "})
    row = (await registers.session.execute(text("SELECT display_name, kind, origin FROM parties WHERE id = :i"), {"i": UUID(bo)})).one()
    assert tuple(row) == ("Bo Ek", "person", "bolaget")
    assert await people.ensure_register_party(registers.ctx, {"name": "Bo Ek"}) == bo

  async def test_a_company_is_found_by_its_org_number(self, registers: Registers) -> None:
    holding = await registers.party("Holding AB", "company", org_number=ORG, origin="manual")
    assert await people.ensure_register_party(registers.ctx, {"name": "Ett annat namn", "org_number": "556000-0001"}) == holding
    new = await people.ensure_register_party(registers.ctx, {"name": "Holding AB", "kind": "company"})
    assert new != holding

  async def test_an_id_must_be_the_companys_own(self, registers: Registers) -> None:
    anna = await registers.party("Anna Ek")
    assert await people.ensure_register_party(registers.ctx, {"party_id": anna}) == anna
    for unknown in (str(uuid4()), "not-an-id"):
      with pytest.raises(people.PartyRefError) as refused:
        await people.ensure_register_party(registers.ctx, {"party_id": unknown})
      assert refused.value.code == "BOLAGET_PARTY_NOT_FOUND"


@pytest.mark.asyncio
class TestPersonPrivate:
  @staticmethod
  async def save(registers: Registers, party_id: str, **input_: Any) -> Any:
    outcome = await people.save_person_private(registers.session, registers.ctx.company_id, party_id, input_)
    return outcome.data["personnummer_masked"] if outcome.ok else outcome.code

  @staticmethod
  async def load(registers: Registers, party_id: str) -> RegisterParty:
    return (await people.load_register_parties(registers.session, registers.ctx.company_id, [party_id, party_id]))[party_id]

  async def test_the_personnummer_is_encrypted_hashed_and_answered_masked(self, registers: Registers) -> None:
    anna = await registers.party("Anna Ek")
    assert await self.save(registers, anna, personnummer="800101-1231") == "XXXXXXXX-1231"
    sql = "SELECT personnummer_encrypted, personnummer_hmac FROM party_person_private WHERE party_id = :p"
    encrypted, hashed = (await registers.session.execute(text(sql), {"p": UUID(anna)})).one()
    assert b"198001011231" not in encrypted
    # crypto.createHmac over the derived key, computed with Node.
    assert hashed == people.personnummer_hmac("198001011231") == "79e4670e1d01de9ed3b7a6b24c237a7aa3dab81d42753b973762f7b33bc1af27"
    company_id = registers.ctx.company_id
    assert await people.load_full_personnummer(registers.session, company_id, [anna]) == {anna: ANNAS_NUMBER}
    assert await people.load_full_identity(registers.session, company_id, [anna]) == {anna: ANNAS_NUMBER}
    assert (await self.load(registers, anna))["personnummer_masked"] == "XXXXXXXX-1231"

  async def test_a_field_not_sent_keeps_its_value_and_a_blank_one_is_cleared(self, registers: Registers) -> None:
    anna = await registers.party("Anna Ek")
    await self.save(registers, anna, personnummer=ANNAS_NUMBER, address_line1=" Storgatan 1 ", city="Lund", country="se", birth_date="1980-01-01")
    assert await self.save(registers, anna, city=None, email="anna@example.se", address_line1=" ", postal_code="222 22") == "XXXXXXXX-1231"
    assert await self.load(registers, anna) == {
      "party_id": anna,
      "name": "Anna Ek",
      "kind": "person",
      "org_number": None,
      "personnummer_masked": "XXXXXXXX-1231",
      "foreign_id_masked": None,
      "birth_date": "1980-01-01",
      "address": {"line1": None, "line2": None, "postal_code": "222 22", "city": None, "country": "SE"},
      "email": "anna@example.se",
    }
    assert await self.save(registers, anna, postal_code="", personnummer="") is None
    cleared = await self.load(registers, anna)
    assert (cleared["address"], cleared["personnummer_masked"]) == (None, None)
    assert await people.load_full_identity(registers.session, registers.ctx.company_id, [anna]) == {}

  async def test_refuses_an_invalid_personnummer_one_already_on_file_and_a_party_of_another_company(
    self, registers: Registers, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    anna, bo = await registers.party("Anna Ek"), await registers.party("Bo Ek")
    assert await self.save(registers, anna, personnummer=ANNAS_NUMBER) == "XXXXXXXX-1231"
    assert await self.save(registers, anna, personnummer=ANNAS_NUMBER) == "XXXXXXXX-1231"
    assert await self.save(registers, bo, personnummer="19800101-1232") == "BOLAGET_PERSONNUMMER_INVALID"
    assert await self.save(registers, bo, personnummer=ANNAS_NUMBER) == "BOLAGET_PERSONNUMMER_TAKEN"
    assert await self.save(registers, str(uuid4()), city="Lund") == "BOLAGET_PARTY_NOT_FOUND"
    # Taken between the check and the write.
    answers(monkeypatch, repository, "personnummer_on_another_party", False)
    assert await self.save(registers, bo, personnummer=ANNAS_NUMBER) == "BOLAGET_PERSONNUMMER_TAKEN"
    assert (await self.load(registers, bo))["personnummer_masked"] is None

  async def test_a_foreign_number_stands_in_for_a_personnummer_in_the_aktiebok_only(self, registers: Registers) -> None:
    hans = await registers.party("Hans Beck")
    await self.save(registers, hans, foreign_id=" DE123456789 ")
    assert (await self.load(registers, hans))["foreign_id_masked"] == "XXXXXXX6789"
    company_id = registers.ctx.company_id
    assert await people.load_full_identity(registers.session, company_id, [hans]) == {hans: "DE123456789"}
    assert await people.load_full_personnummer(registers.session, company_id, [hans]) == {}

  async def test_a_personnummer_that_does_not_decrypt_prints_masked(self, registers: Registers, monkeypatch: pytest.MonkeyPatch) -> None:
    anna = await registers.party("Anna Ek")
    await self.save(registers, anna, personnummer=ANNAS_NUMBER, foreign_id="DE123456789")
    monkeypatch.setattr(settings, "BANKID_ENCRYPTION_KEY", "cd" * 32)
    for load in (people.load_full_identity, people.load_full_personnummer):
      assert await load(registers.session, registers.ctx.company_id, [anna]) == {}

  async def test_a_replaced_address_of_a_holder_is_kept(self, registers: Registers) -> None:
    """ABL 5:3: party_person_private_keep_replaced."""
    anna = await registers.party("Anna Ek")
    await registers.hold(anna)
    await self.save(registers, anna, address_line1="Storgatan 1", city="Lund")
    await self.save(registers, anna, address_line1="Lillgatan 2")
    sql = "SELECT address_line1, city FROM party_person_private_history WHERE party_id = :p"
    assert [tuple(row) for row in await registers.session.execute(text(sql), {"p": UUID(anna)})] == [("Storgatan 1", "Lund")]
