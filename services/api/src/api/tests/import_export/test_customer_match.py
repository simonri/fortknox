"""Port of src/extensions/general/arcim-migration/lib/__tests__/customer-match.test.ts: which existing customer card a provider
customer is. The adoptions run on real cards, mappings and the real RPC."""

from collections.abc import Awaitable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.common.invariants.org_number import party_org_key
from api.customers.protect_personal_number import encrypt_customer_personal_number
from api.migration_providers.customer_match import (
  CustomerCard,
  PartyCandidate,
  PartyFacts,
  adopt_existing_customers,
  build_customer_cards,
  customer_name_key,
  customer_register_facts,
  match_existing_customer,
  sales_invoice_party_facts,
)
from api.tests.import_export.arcim import insert_row
from api.tests.import_export.migration_worker import MigrationJob
from sqlalchemy import text

# Skatteverket's published test personnummer, never an invented one.
PERSON = "195001182046"
OTHER_PERSON = "201212121212"

card = CustomerCard
facts = PartyFacts


@pytest.fixture(autouse=True)
def key(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setenv("PERSONNUMMER_ENCRYPTION_KEY", "customer-match-unit-test-only")


class TestKeys:
  def test_reads_an_org_number_or_personnummer_the_same_in_every_written_form(self) -> None:
    written = ("556677-8899", "16556677-8899", "19500118-2046", "500118-2046", "DE 123 456 789", "  ")
    assert [party_org_key(raw) for raw in written] == ["5566778899", "5566778899", "5001182046", "5001182046", "DE123456789", None]

  def test_folds_case_and_whitespace_out_of_a_name_nothing_else(self) -> None:
    assert customer_name_key("  Anna   EXEMPEL ") == "anna exempel"
    assert customer_name_key("Åsa Ögren") == "åsa ögren"
    assert customer_name_key("Anna Exempel AB") != customer_name_key("Anna Exempel")


class TestMatchExistingCustomer:
  def test_finds_a_hand_made_privatperson_card_by_the_personnummer_the_invoice_carries_as_its_org_number(self) -> None:
    """crm#1294"""
    cards = [card("hand-made", ("5001182046",), number="2329", name="anna exempel"), card("other", name="bo exempel")]
    assert match_existing_customer(facts("5001182046", number="2329", name="anna exempel"), cards) == "hand-made"

  def test_finds_a_card_by_the_source_customer_number_typed_into_it_under_a_longer_name(self) -> None:
    cards = [card("hand-made", number="2329", name="sam daniel exempel")]
    assert match_existing_customer(facts(number="2329", name="sam exempel"), cards) == "hand-made"

  def test_does_not_take_a_customer_number_for_identity_when_the_names_share_no_word(self) -> None:
    # The user numbered the cards their own way: number 12 is someone else.
    assert match_existing_customer(facts(number="12", name="anna prov"), [card("someone-else", number="12", name="bo exempel")]) is None

  def test_finds_a_card_by_a_name_that_differs_only_in_case_and_whitespace(self) -> None:
    cards = [card("hand-made", name=customer_name_key("Anna Exempel"))]
    assert match_existing_customer(facts(name=customer_name_key(" anna  EXEMPEL ")), cards) == "hand-made"

  def test_keeps_two_customers_apart_that_share_a_name_but_not_an_org_number(self) -> None:
    assert match_existing_customer(facts("5599001122", name="exempel ab"), [card("first", ("5566778899",), name="exempel ab")]) is None

  def test_keeps_two_customers_apart_that_share_a_name_but_not_a_personnummer(self) -> None:
    cards = [card("first", (party_org_key(PERSON) or "",), name="anna exempel")]
    assert match_existing_customer(facts(party_org_key(OTHER_PERSON), name="anna exempel"), cards) is None

  def test_keeps_two_customers_apart_that_share_a_name_but_not_a_customer_number(self) -> None:
    assert match_existing_customer(facts(number="202", name="anna exempel"), [card("first", number="101", name="anna exempel")]) is None

  def test_does_not_guess_between_two_cards_with_the_same_name(self) -> None:
    assert match_existing_customer(facts(name="anna exempel"), [card("one", name="anna exempel"), card("two", name="anna exempel")]) is None

  def test_tells_two_cards_on_the_same_identity_apart_by_the_weaker_keys(self) -> None:
    cards = [card("one", ("5566778899",), number="1", name="exempel ab"), card("two", ("5566778899",), number="2", name="exempel ab")]
    assert match_existing_customer(facts("5566778899", number="2"), cards) == "two"
    assert match_existing_customer(facts("5566778899"), cards) is None

  def test_matches_on_the_vat_number_before_the_customer_number_and_the_name(self) -> None:
    cards = [card("by-vat", vat="SE556677889901", name="old name ab"), card("by-name", name="new name ab")]
    assert match_existing_customer(facts(vat="SE556677889901", name="new name ab"), cards) == "by-vat"

  def test_lets_a_strong_key_share_a_card_another_source_customer_maps_to_a_name_never(self) -> None:
    claimed = {"hand-made"}
    cards = [card("hand-made", ("5001182046",), number="2329", name="anna exempel")]
    # The same person entered twice at the source: the personnummer says so.
    assert match_existing_customer(facts("5001182046", number="9001", name="anna exempel"), cards, claimed) == "hand-made"
    # The card's own customer number.
    assert match_existing_customer(facts(number="2329", name="anna exempel"), cards, claimed) == "hand-made"
    # Only the name: someone else with the same name.
    name_only = [card("hand-made", name="anna exempel")]
    assert match_existing_customer(facts(number="9001", name="anna exempel"), name_only, claimed) is None
    assert match_existing_customer(facts(number="9001", name="anna exempel"), name_only) == "hand-made"

  def test_finds_the_hand_made_cards_among_several_customers_that_share_one_org_number(self) -> None:
    """crm#1398: departments of one public authority, one org number, a customer number and a name each. Two were entered by
    hand before the import."""
    cards = [
      card("hand-120", ("2021000001",), number="120", name="myndigheten avdelning a"),
      card("hand-400", ("2021000001",), number="400", name="myndigheten avdelning b"),
    ]

    def department(number: str, name: str) -> PartyFacts:
      return facts("2021000001", number=number, name=name)

    assert match_existing_customer(department("120", "myndigheten, avd a"), cards) == "hand-120"
    assert match_existing_customer(department("400", "myndigheten, avd b"), cards) == "hand-400"
    for number in ("110", "112", "130", "132", "150", "301"):
      assert match_existing_customer(department(number, f"myndigheten avdelning {number}"), cards) is None

  def test_does_not_fold_another_department_into_the_only_card_with_its_org_number(self) -> None:
    cards = [card("hand-120", ("2021000001",), vat="SE202100000101", number="120", name="myndigheten avdelning a")]
    other = "myndigheten avdelning c"
    assert match_existing_customer(facts("2021000001", number="110", name=other), cards) is None
    assert match_existing_customer(facts(vat="SE202100000101", number="110", name=other), cards) is None
    # The department the card is for, and a source record with no number of its own.
    assert match_existing_customer(facts("2021000001", number="120", name="myndigheten avd a"), cards) == "hand-120"
    assert match_existing_customer(facts("2021000001", name=other), cards) == "hand-120"

  def test_keeps_an_org_number_match_under_the_users_own_numbering_when_the_name_is_the_same(self) -> None:
    cards = [card("hand-made", ("5566778899",), number="1", name="exempel ab")]
    assert match_existing_customer(facts("5566778899", number="2329", name="exempel ab"), cards) == "hand-made"

  def test_answers_none_when_nothing_matches(self) -> None:
    assert match_existing_customer(facts(name="anna exempel"), [card("x", name="bo exempel")]) is None
    assert match_existing_customer(facts(), [card("x", name="bo exempel")]) is None


class TestFacts:
  def test_reads_the_fortnox_customer_number_and_the_org_number_field_of_a_sales_invoice(self) -> None:
    customer = {"name": " Anna  Exempel", "identifications": [{"id": "19500118-2046", "schemeId": "SE:ORGNR"}]}
    invoice = {"customer": customer, "_raw": {"CustomerNumber": "2329"}}
    assert sales_invoice_party_facts("fortnox", invoice) == facts("5001182046", None, "2329", "anna exempel")

  def test_takes_no_customer_number_from_a_provider_whose_field_is_an_internal_id(self) -> None:
    invoice = {"customer": {"name": "Anna", "identifications": []}, "_raw": {"CustomerNumber": "7"}}
    assert sales_invoice_party_facts("bokio", invoice).number is None

  def test_reads_the_vat_number_and_customer_number_of_a_register_customer(self) -> None:
    party = {"name": "Exempel AB", "identifications": [{"id": "556677-8899", "schemeId": "SE:ORGNR"}]}
    dto = {"id": "17", "customerNumber": "17", "active": True, "vatNumber": "se 5566778899 01", "party": party}
    assert customer_register_facts("fortnox", dto) == facts("5566778899", "SE556677889901", "17", "exempel ab")


def customer_row(**over: Any) -> dict[str, Any]:
  return {"id": "c", "name": "Anna", "org_number": None, "personal_number": None, "vat_number": None, "customer_number": None, **over}


class TestBuildCustomerCards:
  def test_decrypts_the_personnummer_into_an_identity_key(self) -> None:
    encrypted = encrypt_customer_personal_number("19500118-2046")
    [built] = build_customer_cards([customer_row(name="Anna Exempel", personal_number=encrypted, customer_number=" 2329 ")])
    assert built == card("c", ("5001182046",), None, "2329", "anna exempel")

  def test_leaves_an_undecryptable_personnummer_out_and_keeps_the_card(self) -> None:
    [built] = build_customer_cards([customer_row(personal_number="ab" * 40)])
    assert built == card("c", (), None, None, "anna")


ANNA = facts(number="2329", name="anna exempel")
BEFORE = datetime(2026, 10, 18, 7, 44, 32, tzinfo=UTC)
STARTED = datetime(2026, 10, 18, 8, 32, 56, tzinfo=UTC)
AFTER = datetime(2026, 10, 18, 8, 33, 4, tzinfo=UTC)


class Register:
  """The company's own cards, the job's mappings and the adoption over them."""

  def __init__(self, job: MigrationJob) -> None:
    self.job = job
    self.reads: list[str] = []

  async def card(self, name: str = "Anna Exempel", *, created: datetime = BEFORE, **over: Any) -> str:
    row = {"name": name, "customer_type": "swedish_business", "created_at": created, **over}
    return str(await insert_row(self.job.session, "customers", company_id=self.job.company_id, user_id=self.job.user.id, **row))

  async def hand_made(self) -> str:
    return await self.card(customer_type="individual", personal_number=encrypt_customer_personal_number(PERSON), customer_number="2329")

  async def map(self, source_id: str, target: str) -> None:
    row = {"provider": self.job.provider, "account_key": "5560000000", "resource": "customers", "source_id": source_id, "target_id": UUID(target)}
    await insert_row(self.job.session, "migration_source_records", company_id=self.job.company_id, user_id=self.job.user.id, **row)

  async def adopt(self, *parties: tuple[str, PartyFacts], **over: Any) -> int:
    row = {**await self.job.row(), "state": "running"}
    worker_job = {**row, "id": self.job.id, "company_id": str(self.job.company_id), **over}
    session = self.job.worker_session

    async def within(work: Awaitable[Any]) -> Any:
      self.reads.append("step")
      return await work

    return await adopt_existing_customers(session, worker_job, [PartyCandidate(source, about) for source, about in parties], within)

  async def mappings(self) -> dict[str, str]:
    found = await self.job.session.execute(
      text("SELECT source_id, target_id FROM migration_source_records WHERE company_id = :c ORDER BY source_id"), {"c": self.job.company_id}
    )
    return {row.source_id: str(row.target_id) for row in found}

  @property
  def adoptions(self) -> list[tuple[Any, ...]]:
    return [args for name, args, _ in self.job.calls if name == "adopt_provider_migration_invoice_party"]


@pytest_asyncio.fixture
async def register(job: MigrationJob) -> Register:
  await job.start("fortnox", "customers", phase="import", created_at=STARTED)
  return Register(job)


@pytest.mark.asyncio
class TestAdoptExistingCustomers:
  async def test_maps_an_unmapped_source_customer_onto_the_hand_made_card_before_the_commit(self, register: Register) -> None:
    """crm#1294"""
    hand_made = await register.hand_made()
    assert await register.adopt(("2329", facts(party_org_key(PERSON), number="2329", name="anna exempel"))) == 1
    assert register.adoptions == [(register.job.id, "2329", hand_made)]
    assert await register.mappings() == {"2329": hand_made}

  async def test_leaves_a_source_customer_with_a_mapping_alone_so_a_re_run_creates_and_moves_nothing(self, register: Register) -> None:
    await register.hand_made()
    stub = await register.card("Stub")
    await register.map("2329", stub)
    assert await register.adopt(("2329", ANNA)) == 0
    assert register.adoptions == []
    assert len(register.reads) == 1

  async def test_does_not_hand_one_card_to_a_second_source_customer_of_the_same_connection(self, register: Register) -> None:
    await register.map("1001", await register.card())
    assert await register.adopt(("1002", facts(number="1002", name="anna exempel"))) == 0
    assert register.adoptions == []

  async def test_lets_a_derived_party_id_with_no_source_customer_behind_it_share_a_card(self, register: Register) -> None:
    await register.map("1001", await register.card())
    assert await register.adopt(("invoice-party:abc", facts(name="anna exempel"))) == 1

  async def test_maps_two_source_customers_of_one_batch_onto_two_cards_never_one_card_twice(self, register: Register) -> None:
    hand_made = await register.card()
    parties = [(number, facts(number=number, name="anna exempel")) for number in ("1001", "1002")]
    assert await register.adopt(*parties) == 1
    assert await register.mappings() == {"1001": hand_made}

  async def test_never_folds_a_source_customer_into_a_card_the_job_itself_created(self, register: Register) -> None:
    """Two departments under one org number: the job made a card for the first; the second keeps its own, as
    resolve_provider_migration_party rules."""
    await register.map("1", await register.card("Exempel AB", org_number="556677-8899", created=AFTER))
    assert await register.adopt(("2", facts("5566778899", number="2", name="exempel ab"))) == 0

  async def test_puts_a_customer_entered_twice_at_the_source_on_the_one_card_its_personnummer_names(self, register: Register) -> None:
    hand_made = await register.hand_made()
    await register.map("2329", hand_made)
    assert await register.adopt(("9001", facts(party_org_key(PERSON), number="9001", name="anna exempel"))) == 1
    assert (await register.mappings())["9001"] == hand_made

  async def test_maps_a_visma_register_onto_the_two_hand_made_cards_of_departments_that_share_an_org_number(self, job: MigrationJob) -> None:
    """crm#1398"""
    await job.start("visma", "customers", phase="import", created_at=STARTED)
    register = Register(job)
    cards = {
      number: await register.card(f"Myndigheten Avdelning {letter}", org_number="202100-0001", customer_number=number)
      for number, letter in (("120", "A"), ("400", "B"))
    }
    named = (("110", "Myndigheten Avdelning C"), ("120", "Myndigheten, avd A"), ("400", "Myndigheten, avd B"))
    parties = [(f"visma-{number}", facts("2021000001", number=number, name=customer_name_key(name))) for number, name in named]
    assert await register.adopt(*parties) == 2
    assert await register.mappings() == {"visma-120": cards["120"], "visma-400": cards["400"]}

  async def test_does_nothing_without_the_job_start(self, register: Register) -> None:
    await register.hand_made()
    assert await register.adopt(("2329", ANNA), created_at=None) == 0
    assert register.reads == []

  async def test_creates_nothing_and_calls_nothing_when_no_card_matches(self, register: Register) -> None:
    await register.hand_made()
    assert await register.adopt(("9", facts(party_org_key(OTHER_PERSON), number="9", name="bo prov"))) == 0
    assert register.adoptions == []
