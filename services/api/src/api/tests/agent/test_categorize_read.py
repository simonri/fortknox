"""The assistant's read of a transaction (agent.api.01): ports of src/lib/agent/categorize/__tests__/{read,plan-reads}.test.ts.
storeRead's retry without the reverse_charge_kind column has no counterpart: the migration always has it. categoryForAccount
is tested in tests/bookkeeping/test_proposal.py and, for its representation accounts and the income class, here."""

from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.agent.categorize import read as reads
from api.agent.categorize.read import PlannedRead, assistant_suggestion_from_read, load_reads, plan_assistant_reads, store_read
from api.agent.categorize.read_shape import first_sentence, read_is_fresh, read_leaves_moms_unknown
from api.bookkeeping.category_mapping import build_mapping_result_from_category
from api.bookkeeping.proposal import categorize_body_for, category_for_account
from api.bookkeeping.proposal_preview import to_proposal_lines
from api.bookkeeping.rc_basis_reconcile import reconcile_rc_basis_with_cost_lines
from api.bookkeeping.transaction_entries import build_transaction_entry_lines
from api.reconciliation import db
from api.tests.agent.conftest import Calls, second_company
from api.tests.fixtures.accounted_rows import make_transaction
from api.tests.fixtures.pg import Seeded, insert_transaction
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession


def read(**over: Any) -> dict[str, Any]:
  return {
    "transaction_id": "tx-1",
    "underlag_key": None,
    "has_underlag": False,
    "account": "6570",
    "category": None,
    "vat_treatment": "reverse_charge",
    "reverse_charge": True,
    "confidence": 0.7,
    "model_confidence": "high",
    "agreement": 1,
    "from_candidate": False,
    "reasoning": "Stripe fakturerar från Irland. Omvänd moms gäller.",
    "candidates": [{"account": "6570", "label": "Bankavgifter", "vatTreatment": "exempt", "source": "pattern", "confidence": 0.3}],
    "model": "m",
    **over,
  }


def suggestion(amount: float = -200, entity_type: str | None = "aktiebolag", **over: Any) -> dict[str, Any]:
  made = assistant_suggestion_from_read(read(**over), {"id": "tx-1", "amount": amount}, entity_type)
  assert made is not None
  return made


def previewed(made: dict[str, Any], amount: float) -> list[tuple[str, str, float]]:
  """The lines the booking posts for a suggestion on a purchase, as the review previews them."""
  body = categorize_body_for(made)
  tx = make_transaction(amount=amount, amount_sek=amount, currency="SEK", exchange_rate=1)
  mapping = dict(
    build_mapping_result_from_category(body["category"], tx, True, "aktiebolag", body["vat_treatment"], None, None, body.get("reverse_charge_kind"))
  )
  if body.get("account_override"):
    mapping["debit_account"] = body["account_override"]
  lines = to_proposal_lines(tx, build_transaction_entry_lines(tx, reconcile_rc_basis_with_cost_lines(mapping, {})))
  return [(line["side"], line["account"], float(line["amount"])) for line in lines]


@pytest.mark.parametrize(("read_with", "document", "fresh"), [(None, None, True), ("doc-1", "doc-1", True), (None, "doc-1", False), ("doc-1", "doc-2", False)])
def test_a_read_is_fresh_while_the_transaction_has_the_document_it_was_read_with(read_with: str | None, document: str | None, fresh: bool) -> None:
  assert read_is_fresh({"underlag_key": read_with}, {"document_id": document}) is fresh


class TestAssistantSuggestion:
  def test_an_expense_read_has_the_account_on_the_debit_side(self) -> None:
    made = suggestion(-5.22)
    booking = {"kind": "account", "account": "6570", "vat_treatment": "reverse_charge", "category": "expense_bank_fees"}
    expected = {
      "template_id": "assistant:tx-1",
      "source": "assistant",
      "name_sv": "Bankavgifter",
      "debit_account": "6570",
      "credit_account": "1930",
      "vat_treatment": "reverse_charge",
      "has_underlag": False,
      "description_sv": "Stripe fakturerar från Irland.",
    }
    assert {key: made[key] for key in expected} == expected
    assert booking.items() <= made["booking"].items()

  def test_a_candidate_whose_moms_is_unknown_is_reviewed_with_the_underlags_moms(self) -> None:
    unknown = {"account": "5010", "label": "Lokalhyra", "vatTreatment": None, "vatUnknown": True, "source": "counterparty_template", "confidence": 0.9}
    made = suggestion(-725, account="5010", vat_treatment=None, reverse_charge=False, from_candidate=True, has_underlag=True, candidates=[unknown])
    assert made["vat_unknown"] is True and made["requires_review"] is True
    assert (made["booking"]["kind"], made["booking"]["account"], made["booking"]["vat_treatment"]) == ("account", "5010", "standard_25")

  @pytest.mark.parametrize(
    ("account", "from_candidate", "vat_treatment", "unknown"),
    [("5010", True, None, True), ("5010", True, "reverse_charge", False), ("5010", False, None, False), ("6570", True, None, False)],
  )
  def test_only_a_candidate_pick_with_nothing_read_in_its_place_leaves_moms_unknown(
    self, account: str, from_candidate: bool, vat_treatment: str | None, unknown: bool
  ) -> None:
    candidates = [{"account": "5010", "vatUnknown": True}]
    picked = {"account": account, "from_candidate": from_candidate, "vat_treatment": vat_treatment, "candidates": candidates}
    assert read_leaves_moms_unknown(picked) is unknown

  def test_an_income_account_goes_on_the_credit_side(self) -> None:
    made = suggestion(1000, None, account="3001", vat_treatment="standard_25", candidates=[])
    assert (made["debit_account"], made["credit_account"], made["booking"]["category"]) == ("1930", "3001", "income_services")
    assert made["name_sv"] != "3001"

  def test_a_read_with_no_moms_stays_free_of_moms_on_a_balance_sheet_account_too(self) -> None:
    """crm#1275: the suggestion took the category default and offered 1630 with 25 %."""
    candidate = {"account": "1630", "label": "Insättning skattekonto", "vatTreatment": None, "source": "pattern", "confidence": 0.09}
    made = suggestion(-12225, account="1630", vat_treatment=None, reverse_charge=False, candidates=[candidate])
    assert (made["booking"]["account"], made["booking"]["vat_treatment"]) == ("1630", "exempt")
    assert previewed(made, -12225) == [("debet", "1630", 12225), ("kredit", "1930", 12225)]

  def test_a_purchase_bought_abroad_is_cost_against_the_bank(self) -> None:
    made = suggestion(-473.63, account="5890", category="expense_travel", vat_treatment="exempt", reverse_charge=False, candidates=[])
    assert previewed(made, -473.63) == [("debet", "5890", 473.63), ("kredit", "1930", 473.63)]

  def test_carries_a_service_from_outside_the_eu_to_the_booking(self) -> None:
    """Ruta 22's basis in the preview and in the body."""
    made = suggestion(account="5420", category="expense_software", reverse_charge_kind="non_eu_services", candidates=[])
    assert made["booking"] == {
      "kind": "account",
      "account": "5420",
      "vat_treatment": "reverse_charge",
      "category": "expense_software",
      "reverse_charge_kind": "non_eu_services",
    }
    assert {("debet", "4531", 200), ("kredit", "4598", 200), ("debet", "2645", 50), ("kredit", "2614", 50)} <= set(previewed(made, -200))
    body = categorize_body_for(made)
    assert (body["vat_treatment"], body["reverse_charge_kind"]) == ("reverse_charge", "non_eu_services")

  def test_a_reverse_charge_that_names_no_box_books_as_an_eu_service(self) -> None:
    made = suggestion(account="5420", category="expense_software", candidates=[])
    assert "reverse_charge_kind" not in made["booking"] and "reverse_charge_kind" not in categorize_body_for(made)
    accounts = [account for _, account, _ in previewed(made, -200)]
    assert "4535" in accounts and "4531" not in accounts

  def test_drops_a_box_from_a_read_whose_treatment_is_not_reverse_charge(self) -> None:
    made = suggestion(account="5420", category="expense_software", vat_treatment="standard_25", reverse_charge_kind="non_eu_services", candidates=[])
    assert "reverse_charge_kind" not in made["booking"]

  def test_is_nothing_when_the_assistant_found_nothing_that_fits(self) -> None:
    assert assistant_suggestion_from_read(read(account=None), {"id": "tx-1", "amount": -1}) is None


@pytest.mark.parametrize(
  ("account", "entity_type", "preferred", "category"),
  [
    ("5410", None, "expense_office", "expense_office"),
    ("5420", None, None, "expense_software"),
    ("6072", None, None, "expense_representation"),
    # accounted#86: the deductible 6071 is representation too, so it does not slip past the grant refusal of representation.
    ("6071", None, None, "expense_representation"),
    ("6070", "aktiebolag", None, "expense_representation"),
    ("3990", None, None, "income_other"),
    ("7631", None, None, "expense_other"),
  ],
)
def test_category_for_account(account: str, entity_type: str | None, preferred: str | None, category: str) -> None:
  assert category_for_account(account, entity_type, preferred) == category


def test_first_sentence_cuts_at_the_first_full_stop() -> None:
  assert first_sentence("En mening. En till.") == "En mening."
  assert first_sentence("Utan punkt") == "Utan punkt"


@pytest.mark.asyncio
class TestStoreRead:
  async def test_stores_the_read_with_its_box_and_replaces_it(self, session: AsyncSession, tenant: Seeded) -> None:
    tx, company = str(await insert_transaction(session, tenant.company_id, tenant.user_id)), str(tenant.company_id)
    await store_read(session, company, read(transaction_id=tx, reverse_charge_kind="non_eu_services"))
    stored = (await load_reads(session, company, [tx]))[tx]
    assert (stored["company_id"], stored["reverse_charge_kind"], stored["confidence"]) == (company, "non_eu_services", 0.7)
    assert stored["candidates"] == read()["candidates"]
    await store_read(session, company, read(transaction_id=tx, account="5410"))
    stored = (await load_reads(session, company, [tx]))[tx]
    assert (stored["account"], stored["reverse_charge_kind"]) == ("5410", None)
    assert await load_reads(session, str(await second_company(session, tenant)), [tx]) == {}

  async def test_fails_when_the_database_refuses_it(self, session: AsyncSession, tenant: Seeded) -> None:
    with pytest.raises(SQLAlchemyError):
      await store_read(session, str(tenant.company_id), read(transaction_id=str(uuid4())))


@pytest.mark.asyncio
class TestPlanAssistantReads:
  NOW = datetime(2026, 10, 26, 12, tzinfo=UTC)

  @pytest.fixture(autouse=True)
  def _no_sandbox(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reads.onboarding, "is_sandbox_company", Calls(False))

  async def transaction(self, session: AsyncSession, tenant: Seeded, company_id: UUID, day: int = 20, month: int = 10) -> str:
    return str(await insert_transaction(session, company_id, tenant.user_id, transaction_date=date(2026, month, day)))

  async def plan(self, session: AsyncSession, per_run: int = 10, per_company: int = 5) -> list[PlannedRead]:
    return await plan_assistant_reads(session, per_run=per_run, per_company=per_company, window_days=45, now=self.NOW)

  async def test_plans_the_newest_unread_transactions_within_the_bounds(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reads, "has_capability", Calls(True))
    await session.execute(
      text("""
        INSERT INTO company_settings (company_id, user_id, vat_registered) VALUES (:c, :u, true)
        ON CONFLICT (company_id) DO UPDATE SET vat_registered = true
      """),
      {"c": tenant.company_id, "u": tenant.user_id},
    )
    other = await second_company(session, tenant)
    newest, second, third = [await self.transaction(session, tenant, tenant.company_id, day) for day in (24, 23, 22)]
    theirs = await self.transaction(session, tenant, other, 21)
    await self.transaction(session, tenant, tenant.company_id, 1, month=9)
    booked, ignored, private, fresh = [await self.transaction(session, tenant, tenant.company_id, 25) for _ in range(4)]
    await session.execute(text("UPDATE transactions SET is_business = true WHERE id = CAST(:t AS uuid)"), {"t": booked})
    await session.execute(text("UPDATE transactions SET is_ignored = true WHERE id = CAST(:t AS uuid)"), {"t": ignored})
    await session.execute(text("UPDATE transactions SET is_business = false WHERE id = CAST(:t AS uuid)"), {"t": private})
    await store_read(session, str(tenant.company_id), read(transaction_id=fresh))

    planned = await self.plan(session)
    assert [item.tx["id"] for item in planned] == [newest, second, third, theirs]
    assert (planned[0].company_id, planned[0].entity_type, planned[0].vat_registered) == (str(tenant.company_id), "aktiebolag", True)
    assert [item.tx["id"] for item in await self.plan(session, per_company=2)] == [newest, second, theirs]
    assert [item.tx["id"] for item in await self.plan(session, per_run=1)] == [newest]

  async def test_skips_a_sandbox_and_a_company_without_the_capability(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    other = await second_company(session, tenant)
    await self.transaction(session, tenant, tenant.company_id)
    await self.transaction(session, tenant, other)
    monkeypatch.setattr(reads, "has_capability", Calls(lambda _session, company_id, _capability: str(company_id) != str(tenant.company_id)))
    assert [item.company_id for item in await self.plan(session)] == [str(other)]
    monkeypatch.setattr(reads.onboarding, "is_sandbox_company", Calls(True))
    assert await self.plan(session) == []

  async def test_skips_a_company_whose_legal_form_or_vat_status_cannot_be_read(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """Not guessed as an unregistered enskild firma: the company waits for the next run."""
    monkeypatch.setattr(reads, "has_capability", Calls(True))
    other = await second_company(session, tenant)
    await self.transaction(session, tenant, tenant.company_id, 20)
    theirs = await self.transaction(session, tenant, other, 19)
    one = db.one

    async def failing(session_: AsyncSession, sql: str, params: dict[str, Any]) -> Any:
      broken = "vat_registered" in sql and params.get("company_id") == str(tenant.company_id)
      return await one(session_, "SELECT * FROM no_such_table" if broken else sql, params)

    monkeypatch.setattr(db, "one", failing)
    assert [(item.company_id, item.tx["id"]) for item in await self.plan(session)] == [(str(other), theirs)]

  @pytest.mark.parametrize(("table", "failure"), [("transactions", "candidates"), ("transaction_assistant_reads", "freshness")])
  async def test_a_failed_read_fails_the_run(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch, table: str, failure: str) -> None:
    """Never an empty plan, and never everything read again."""
    await self.transaction(session, tenant, tenant.company_id)
    rows = db.rows

    async def failing(session_: AsyncSession, sql: str, params: dict[str, Any]) -> Any:
      return await rows(session_, "SELECT * FROM no_such_table" if f"FROM {table} " in " ".join(sql.split()) else sql, params)

    monkeypatch.setattr(db, "rows", failing)
    with pytest.raises(RuntimeError, match=f"assistant read {failure} failed"):
      await self.plan(session)
