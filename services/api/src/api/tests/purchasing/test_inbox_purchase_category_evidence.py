"""Port of src/lib/categories/__tests__/inbox-purchase-category.test.ts (27 cases): the evidence an inbox item's
purchase category is proposed from, read against real templates and suppliers. An unreadable table is a failed read
injected at the repository; the reads are counted there too."""

from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.zod import ZodValidationError, parse
from api.documents import repository
from api.documents.repository import Fetched
from api.models.user import User
from api.supplier_invoices.inbox_purchase_category import (
  InboxPurchaseCategorySchema,
  person_words_on,
  resolve_inbox_purchase_categories,
  resolve_inbox_purchase_category_choices,
  template_purchase_account,
)
from api.supplier_invoices.purchase_category_override import read_purchase_category_override
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

VERSION = "pc-2026-10"


def reading(**overrides: Any) -> dict[str, Any]:
  return {
    "documentKind": "supplier_invoice",
    "supplier": {"name": "Telia Company AB"},
    "invoice": {"currency": "SEK"},
    "lineItems": [],
    "totals": {"total": 499},
    **overrides,
  }


def chosen(code: str) -> dict[str, Any]:
  return reading(purchaseCategory={"code": code, "source": "person", "set_at": "x"})


class Reads:
  """Every read of the evidence, and the tables whose read fails."""

  def __init__(self) -> None:
    self.tables: list[str] = []
    self.failing: set[str] = set()


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> Reads:
  spy, fetch = Reads(), repository.fetch

  async def spied(session: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> Fetched:
    table = next(t for t in ("categorization_templates", "suppliers") if f"FROM {t}" in sql)
    spy.tables.append(table)
    if table in spy.failing:
      return Fetched(rows=[], error={"message": "statement timeout"})
    return await fetch(session, sql, params)

  monkeypatch.setattr(repository, "fetch", spied)
  return spy


@pytest.fixture
def template(session: AsyncSession, company: UUID, user: User) -> Callable[..., Any]:
  async def insert(**overrides: Any) -> None:
    values = {
      "company_id": company,
      "user_id": user.id,
      "counterparty_name": "telia company",
      "counterparty_aliases": [],
      "debit_account": "6212",
      "credit_account": "1930",
      "occurrence_count": 12,
      "corrections": 0,
      "source": "auto_learned",
      "is_active": True,
      **overrides,
    }
    await session.execute(text(f"INSERT INTO categorization_templates ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)

  return insert


@pytest.fixture
def supplier(session: AsyncSession, company: UUID, user: User) -> Callable[..., Any]:
  async def insert(**overrides: Any) -> UUID:
    values = {"id": uuid4(), "company_id": company, "user_id": user.id, "name": "Leverantör", **overrides}
    await session.execute(text(f"INSERT INTO suppliers ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)
    return values["id"]

  return insert


class TestPersonWordsOn:
  def test_reads_the_caption_the_note_and_the_typed_answers_the_chat_kept_nothing_else(self) -> None:
    assert person_words_on({"channel": "whatsapp", "caption": " Sen middag "}) == "Sen middag"
    assert person_words_on({"user_note": "Till kontoret", "context_answer": {"raw_answer": "fika", "answered_at": "x"}}) == "Till kontoret\nfika"
    assert person_words_on({"representation": {"raw_answer": "Anna, kund", "participants": []}}) == "Anna, kund"
    assert person_words_on({"channel": "mail_hunt", "mail_subject": "Kvitto", "mail_from": "shop@example.com"}) is None
    assert person_words_on({"caption": "  "}) is None
    assert person_words_on(None) is None
    assert person_words_on("caption") is None


class TestReadPurchaseCategoryOverride:
  def test_reads_a_persons_choice_of_a_known_code_and_nothing_else(self) -> None:
    code = "expense.equipment.hardware"
    assert read_purchase_category_override({"purchaseCategory": {"code": code, "source": "person", "set_at": "x"}}) == code
    assert read_purchase_category_override({"purchaseCategory": {"code": code, "source": "model"}}) is None
    assert read_purchase_category_override({"purchaseCategory": {"code": "nope", "source": "person"}}) is None
    assert read_purchase_category_override({"purchaseCategory": code}) is None
    assert read_purchase_category_override(None) is None


def pattern(*lines: tuple[str, str, str, float]) -> list[dict[str, Any]]:
  return [{"account": a, "type": t, "side": s, "vat_rate" if t == "vat" else "ratio": n} for a, t, s, n in lines]


class TestTemplatePurchaseAccount:
  def test_takes_the_cost_side_of_a_single_line_purchase_template(self) -> None:
    assert template_purchase_account({"debit_account": "6212", "credit_account": "1930", "line_pattern": None}) == "6212"

  def test_has_no_purchase_account_for_an_income_or_transfer_template(self) -> None:
    assert template_purchase_account({"debit_account": "1930", "credit_account": "3001", "line_pattern": None}) is None
    assert template_purchase_account({"debit_account": "1930", "credit_account": "1940", "line_pattern": None}) is None

  def test_takes_the_largest_cost_line_of_a_pattern_the_reverse_charge_basis_pair_set_aside(self) -> None:
    basis = pattern(
      ("5420", "business", "debit", 1),
      ("4535", "business", "debit", 1),
      ("4598", "business", "credit", 1),
      ("2645", "vat", "debit", 0.25),
      ("2614", "vat", "credit", 0.25),
    )
    assert template_purchase_account({"debit_account": "5420", "credit_account": "1930", "line_pattern": basis}) == "5420"
    split = pattern(("6110", "business", "debit", 0.3), ("5410", "business", "debit", 0.7), ("2641", "vat", "debit", 0.25))
    assert template_purchase_account({"debit_account": "6110", "credit_account": "1930", "line_pattern": split}) == "5410"

  def test_refuses_a_pattern_whose_cost_lines_tie(self) -> None:
    tie = pattern(("6110", "business", "debit", 0.5), ("5410", "business", "debit", 0.5))
    assert template_purchase_account({"debit_account": "6110", "credit_account": "1930", "line_pattern": tie}) is None


MOBILE = {"code": "expense.telecom.mobile", "source": "counterparty", "level": "Stark", "version": VERSION}
INTERNET = {"code": "expense.telecom.internet", "source": "instruction", "level": "Ditt val", "version": VERSION}


@pytest.mark.asyncio
class TestResolveInboxPurchaseCategories:
  async def resolve(self, session: AsyncSession, company: UUID, extracted: Any, **row: Any) -> Any:
    out = await resolve_inbox_purchase_categories(session, company, [{"id": "a", "extracted_data": extracted, **row}])
    assert list(out) == ["a"]
    return out["a"]

  async def test_answers_a_persons_choice_without_reading_anything(self, session: AsyncSession, company: UUID, reads: Reads) -> None:
    assert await self.resolve(session, company, chosen("expense.equipment.furniture")) == {
      "code": "expense.equipment.furniture",
      "source": "person",
      "level": "Ditt val",
      "version": VERSION,
    }
    assert reads.tables == []

  async def test_answers_none_for_an_item_without_a_reading(self, session: AsyncSession, company: UUID, reads: Reads) -> None:
    assert await self.resolve(session, company, None) is None
    assert reads.tables == []

  async def test_reads_the_counterpartys_history_by_its_normalized_name_stark(self, session: AsyncSession, company: UUID, template: Any) -> None:
    await template()
    out = await self.resolve(session, company, reading())
    assert out == MOBILE
    assert InboxPurchaseCategorySchema.model_validate(out).model_dump() == out
    # Another company's history is not this one's.
    assert await self.resolve(session, uuid4(), reading()) is None

  async def test_finds_a_renamed_template_through_its_aliases_whatever_the_name_holds(self, session: AsyncSession, company: UUID, template: Any) -> None:
    await template(counterparty_name="mobilen", counterparty_aliases=["telia company"])
    assert (await self.resolve(session, company, reading()))["code"] == "expense.telecom.mobile"
    await template(counterparty_name="bensinen", counterparty_aliases=["preem, \"mack\" ab"], debit_account="5611")
    assert (await self.resolve(session, company, reading(supplier={"name": 'Preem, "Mack" AB'})))["code"] == "expense.vehicle.fuel"

  async def test_counts_corrections_against_the_history(self, session: AsyncSession, company: UUID, template: Any) -> None:
    await template(occurrence_count=4, corrections=2)
    assert await self.resolve(session, company, reading()) == {**MOBILE, "level": "Trolig"}

  async def test_never_treats_a_system_default_template_as_history(self, session: AsyncSession, company: UUID, template: Any) -> None:
    await template(source="sni_default")
    assert await self.resolve(session, company, reading()) is None

  async def test_suggests_the_matched_suppliers_default_account_when_the_lines_carry_none(self, session: AsyncSession, company: UUID, supplier: Any) -> None:
    supplier_id = await supplier(default_expense_account="6530")
    out = await self.resolve(session, company, reading(supplier={"name": "Byrån AB"}), matched_supplier_id=supplier_id)
    assert (out["code"], out["source"], out["level"]) == ("expense.professional_services.accounting", "account", "Trolig")

  async def test_takes_the_lines_own_account_suggestion_over_the_suppliers_default_account(
    self, session: AsyncSession, company: UUID, supplier: Any, reads: Reads
  ) -> None:
    supplier_id = await supplier(default_expense_account="5410")
    lines = [
      {"description": "Del 1", "lineTotal": 100, "accountSuggestion": "6530"},
      {"description": "Del 2", "lineTotal": 50, "accountSuggestion": "6530"},
    ]
    out = await self.resolve(session, company, reading(supplier={"name": None}, lineItems=lines), matched_supplier_id=supplier_id)
    assert (out["code"], out["source"]) == ("expense.professional_services.accounting", "account")
    # The supplier is read only for its instruction; no template is looked up without a name.
    assert reads.tables == ["suppliers"]

  async def test_proposes_the_suppliers_instruction_as_ditt_val_over_the_learned_history(
    self, session: AsyncSession, company: UUID, template: Any, supplier: Any
  ) -> None:
    await template()
    supplier_id = await supplier(default_expense_account="6212", default_purchase_category="expense.telecom.internet")
    out = await self.resolve(session, company, reading(), matched_supplier_id=supplier_id)
    assert out == INTERNET
    assert InboxPurchaseCategorySchema.model_validate(out).model_dump() == out
    # Another company's supplier gives this one no instruction.
    assert await self.resolve(session, uuid4(), reading(), matched_supplier_id=supplier_id) is None

  async def test_a_caption_or_note_the_person_sent_with_the_item_outranks_the_suppliers_instruction(
    self, session: AsyncSession, company: UUID, template: Any, supplier: Any
  ) -> None:
    await template()
    supplier_id = await supplier(default_expense_account="6212", default_purchase_category="expense.telecom.internet")
    context = {"channel": "whatsapp", "caption": "Till kontoret"}
    assert await self.resolve(session, company, reading(), matched_supplier_id=supplier_id, channel_context=context) is None

  async def test_never_lets_the_instruction_override_a_persons_choice_and_reads_nothing_for_it(
    self, session: AsyncSession, company: UUID, supplier: Any, reads: Reads
  ) -> None:
    supplier_id = await supplier(default_purchase_category="expense.telecom.internet")
    out = await self.resolve(session, company, chosen("expense.equipment.hardware"), matched_supplier_id=supplier_id)
    assert (out["code"], out["source"], out["level"]) == ("expense.equipment.hardware", "person", "Ditt val")
    assert reads.tables == []

  async def test_applies_the_instruction_to_an_item_with_no_reading_yet_and_ignores_a_code_it_does_not_know(
    self, session: AsyncSession, company: UUID, supplier: Any
  ) -> None:
    known = await supplier(default_purchase_category="expense.equipment.tools")
    # The column's shape check lets a code of another taxonomy version through.
    gone = await supplier(name="Annan", default_purchase_category="expense.gone.code")
    rows = [{"id": "a", "extracted_data": None, "matched_supplier_id": known}, {"id": "b", "extracted_data": None, "matched_supplier_id": gone}]
    out = await resolve_inbox_purchase_categories(session, company, rows)
    assert out["a"] == {"code": "expense.equipment.tools", "source": "instruction", "level": "Ditt val", "version": VERSION}
    assert out["b"] is None

  async def test_keeps_the_instruction_when_the_history_cannot_be_read(self, session: AsyncSession, company: UUID, supplier: Any, reads: Reads) -> None:
    supplier_id = await supplier(default_purchase_category="expense.telecom.internet")
    reads.failing = {"categorization_templates"}
    assert await self.resolve(session, company, reading(), matched_supplier_id=supplier_id) == INTERNET

  async def test_falls_back_to_the_learned_proposal_when_the_supplier_cannot_be_read(
    self, session: AsyncSession, company: UUID, template: Any, supplier: Any, reads: Reads
  ) -> None:
    await template()
    supplier_id = await supplier(default_purchase_category="expense.telecom.internet")
    reads.failing = {"suppliers"}
    assert await self.resolve(session, company, reading(), matched_supplier_id=supplier_id) == MOBILE

  async def test_falls_back_to_the_reading_alone_when_the_history_cannot_be_read(
    self, session: AsyncSession, company: UUID, template: Any, reads: Reads
  ) -> None:
    await template(counterparty_name="taxi kurir")
    reads.failing = {"categorization_templates"}
    out = await self.resolve(session, company, reading(documentKind="receipt", merchantCategory="taxi", supplier={"name": "Taxi Kurir"}))
    assert (out["code"], out["source"]) == ("expense.travel.taxi", "merchant_category")

  async def test_reads_a_whole_page_in_one_round_of_queries(self, session: AsyncSession, company: UUID, template: Any, reads: Reads) -> None:
    await template()
    chair = reading(supplier={"name": "Okänd"}, lineItems=[{"description": "Kontorsstol", "lineTotal": 1}])
    rows = [{"id": "a", "extracted_data": reading()}, {"id": "b", "extracted_data": reading()}, {"id": "c", "extracted_data": chair}]
    out = await resolve_inbox_purchase_categories(session, company, rows)
    assert (out["a"], out["b"]) == (MOBILE, MOBILE)
    assert out["c"] is not None and (out["c"]["code"], out["c"]["source"]) == ("expense.equipment.furniture", "lines")
    assert reads.tables == ["categorization_templates"] * 2


@pytest.mark.asyncio
class TestResolveInboxPurchaseCategoryChoices:
  async def test_reads_the_evidence_under_a_persons_choice_and_offers_what_the_history_alone_says(
    self, session: AsyncSession, company: UUID, template: Any
  ) -> None:
    await template()
    out = await resolve_inbox_purchase_category_choices(session, company, {"id": "a", "extracted_data": chosen("expense.equipment.furniture")})
    assert out["proposal"] == {"code": "expense.equipment.furniture", "source": "person", "level": "Ditt val", "version": VERSION}
    assert out["alternatives"] == [{"code": "expense.telecom.mobile", "source": "counterparty"}]

  async def test_offers_the_suppliers_instruction_under_a_choice_on_the_item(self, session: AsyncSession, company: UUID, template: Any, supplier: Any) -> None:
    await template()
    supplier_id = await supplier(default_purchase_category="expense.telecom.internet")
    row = {"id": "a", "extracted_data": chosen("expense.equipment.furniture"), "matched_supplier_id": supplier_id}
    out = await resolve_inbox_purchase_category_choices(session, company, row)
    assert out["proposal"] is not None
    assert (out["proposal"]["code"], out["proposal"]["source"]) == ("expense.equipment.furniture", "person")
    assert out["alternatives"] == [
      {"code": "expense.telecom.internet", "source": "instruction"},
      {"code": "expense.telecom.mobile", "source": "counterparty"},
    ]

  async def test_offers_the_categories_of_a_shared_booked_account_where_the_proposal_stays_none(
    self, session: AsyncSession, company: UUID, template: Any
  ) -> None:
    await template(counterparty_name="clas ohlson", debit_account="5410")
    out = await resolve_inbox_purchase_category_choices(session, company, {"id": "a", "extracted_data": reading(supplier={"name": "Clas Ohlson"})})
    assert out["proposal"] is None
    assert [a["code"] for a in out["alternatives"]] == ["expense.equipment.hardware", "expense.equipment.furniture", "expense.equipment.tools"]

  async def test_falls_back_to_the_reading_alone_when_the_history_cannot_be_read(self, session: AsyncSession, company: UUID, reads: Reads) -> None:
    reads.failing = {"categorization_templates"}
    extracted = reading(documentKind="receipt", merchantCategory="restaurant", supplier={"name": "Bistro Norr"})
    out = await resolve_inbox_purchase_category_choices(session, company, {"id": "a", "extracted_data": extracted})
    assert out["proposal"] is None
    assert [a["source"] for a in out["alternatives"]] == ["merchant_category"] * 3

  async def test_answers_nothing_for_an_item_with_nothing_to_go_on_reading_nothing(self, session: AsyncSession, company: UUID, reads: Reads) -> None:
    out = await resolve_inbox_purchase_category_choices(session, company, {"id": "a", "extracted_data": None})
    assert out == {"proposal": None, "alternatives": []}
    assert reads.tables == []


@pytest.mark.parametrize("off", [{"code": "expense.telecom"}, {"source": "model"}, {"level": "Svag"}, {"version": "pc-2026-09"}])
def test_the_contract_refuses_what_the_taxonomy_does_not_hold(off: dict[str, str]) -> None:
  with pytest.raises(ZodValidationError):
    parse(InboxPurchaseCategorySchema, {**MOBILE, **off})
