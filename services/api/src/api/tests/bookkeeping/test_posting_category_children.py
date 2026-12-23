"""Port of src/lib/posting/__tests__/category-children.test.ts: one category list, the port's keys the top level and the
inbox's purchase codes their children ('<key>.<item>'). The port accepts a key or a known child under its own parent and
refuses everything else, so strict stops a posting with a made-up child before anything is drafted and shadow posts it
without the event."""

from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.posting_categories import BUSINESS_EVENT_CATEGORIES, BUSINESS_EVENT_CATEGORY_PATTERN, is_business_event_category
from api.bookkeeping.posting_mode import PostingEventsMode
from api.bookkeeping.posting_port import BusinessEventInvalidError, PostingPort, build_row
from api.supplier_invoices.purchase_categories import PURCHASE_CATEGORY_CODES
from api.tests.bookkeeping.posting_port_doubles import FakeAdapter, events_of
from api.tests.fixtures.pg import seed_company
from sqlalchemy.ext.asyncio import AsyncSession


class TestIsBusinessEventCategory:
  def test_accepts_every_key_of_the_closed_list(self) -> None:
    for category in BUSINESS_EVENT_CATEGORIES:
      assert is_business_event_category(category.key), category.key

  def test_accepts_every_purchase_code_each_a_child_of_a_key_in_the_shape_and_length_the_database_checks(self) -> None:
    for code in PURCHASE_CATEGORY_CODES:
      assert is_business_event_category(code), code
      assert BUSINESS_EVENT_CATEGORY_PATTERN.match(code), code
      assert len(code) <= 64
    assert is_business_event_category("expense.software.saas")
    assert is_business_event_category("expense.fees.memberships")

  @pytest.mark.parametrize(
    "value",
    [
      pytest.param("expense.software.made_up", id="an unknown child of a real key"),
      pytest.param("expense.travel.saas", id="a known item under another parent"),
      pytest.param("expense.education.memberships", id="a moved item under its old parent"),
      pytest.param("expense.made_up.saas", id="a child of a key that does not exist"),
      pytest.param("expense.software.saas.annual", id="a grandchild"),
      pytest.param("expense.made_up", id="an unknown top-level key"),
      pytest.param("expense_software", id="a transaction category"),
      pytest.param("Expense.Software.SaaS", id="a key in the wrong case"),
      pytest.param("expense.software.", id="a trailing dot"),
      pytest.param("", id="an empty string"),
    ],
  )
  def test_refuses(self, value: str) -> None:
    assert is_business_event_category(value) is False

  @pytest.mark.parametrize("value", [None, 42, {}, ["expense.software"]])
  def test_refuses_what_is_not_a_string(self, value: Any) -> None:
    assert is_business_event_category(value) is False


COMPANY = "11111111-1111-4111-8111-111111111111"
EVENT_ID = "33333333-3333-4333-8333-333333333333"
EVENT: dict[str, Any] = {
  "kind": "purchase.document_booked",
  "category": "expense.software.saas",
  "occurredOn": "2026-10-17",
  "currency": "SEK",
  "amount": 1250,
}
INPUT: dict[str, Any] = {
  "fiscal_period_id": "period-1",
  "entry_date": "2026-10-17",
  "description": "Programvaruabonnemang",
  "source_type": "inbox_item",
  "lines": [
    {"account_number": "5420", "debit_amount": 1000, "credit_amount": 0},
    {"account_number": "2641", "debit_amount": 250, "credit_amount": 0},
    {"account_number": "1930", "debit_amount": 0, "credit_amount": 1250},
  ],
}


class TestBuildRow:
  @pytest.mark.parametrize("category", ["expense.software.saas", "expense.fees.collection", "expense.fees"])
  def test_keeps_the_finest_key_the_producer_knows(self, category: str) -> None:
    assert build_row(COMPANY, {**EVENT, "category": category}, lambda: EVENT_ID)["category"] == category

  @pytest.mark.parametrize("category", ["expense.software.made_up", "expense.travel.saas"])
  def test_refuses_an_unknown_child_or_a_known_item_under_another_parent(self, category: str) -> None:
    with pytest.raises(BusinessEventInvalidError, match="POSTING_EVENT_INVALID: unknown category"):
      build_row(COMPANY, {**EVENT, "category": category}, lambda: EVENT_ID)


@pytest.mark.asyncio
class TestThePortWithAChildCategory:
  async def _post(self, session: AsyncSession, mode: PostingEventsMode, adapter: Any, company_id: UUID, category: str) -> None:
    port = PostingPort(adapter=adapter, mode=lambda: mode, new_id=lambda: EVENT_ID)
    await port.post_journal_entry(session, company_id, "u", event={**EVENT, "category": category}, input_=INPUT)

  async def test_strict_records_an_inbox_key_as_the_events_category_and_posts_with_the_link(self, session: AsyncSession) -> None:
    company_id, adapter = (await seed_company(session)).company_id, FakeAdapter()
    await self._post(session, "strict", adapter, company_id, "expense.software.saas")
    assert [(row["id"], row["category"]) for row in await events_of(session, company_id)] == [(EVENT_ID, "expense.software.saas")]
    adapter.create_journal_entry.assert_awaited_once()

  async def test_strict_an_unknown_child_stops_the_posting_before_the_adapter_drafts_anything(self, session: AsyncSession) -> None:
    company_id, adapter = (await seed_company(session)).company_id, FakeAdapter()
    with pytest.raises(BusinessEventInvalidError, match="POSTING_EVENT_INVALID"):
      await self._post(session, "strict", adapter, company_id, "expense.software.made_up")
    assert await events_of(session, company_id) == []
    assert adapter.called == []

  async def test_shadow_an_unknown_child_is_logged_and_the_posting_goes_ahead_without_the_event(self, session: AsyncSession) -> None:
    company_id, adapter = (await seed_company(session)).company_id, FakeAdapter()
    await self._post(session, "shadow", adapter, company_id, "expense.travel.saas")
    assert await events_of(session, company_id) == []
    adapter.create_journal_entry.assert_awaited_once()
