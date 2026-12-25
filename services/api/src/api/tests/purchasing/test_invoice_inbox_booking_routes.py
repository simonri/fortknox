"""Port of suggest-booking.test.ts (24 cases, src/extensions/general/invoice-inbox/__tests__).

The TS mocked evaluateMappingRules and resolveSettlementAccount; here the same seams are monkeypatched on the route
module and every row a queued result stood for is a row the case inserts. book-direct-route.test.ts is
test_invoice_inbox_book_direct_route.py.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.supplier_invoices import inbox_item_routes
from api.tests.banking.conftest import insert_inbox_item, insert_transaction, replica
from api.tests.fixtures.pg import insert_company, insert_user
from api.tests.purchasing.conftest import fetch_row
from api.tests.purchasing.inbox_harness import body_of, make_ctx, make_request, route
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# ── suggest-booking.test.ts ──────────────────────────────────────────────────────────────────────────────────────


def mapping_result(**over: Any) -> dict[str, Any]:
  """An ordinary domestic expense the konteringskarta already recognises."""
  out: dict[str, Any] = {
    "rule": None,
    "template_id": "tmpl-1",
    "debit_account": "5410",
    "credit_account": "1930",
    "risk_level": "low",
    "confidence": 0.92,
    "requires_review": False,
    "default_private": False,
    "vat_lines": [],
    "description": "Elgiganten",
  }
  for key, value in over.items():
    if value is _ABSENT:
      out.pop(key, None)
    else:
      out[key] = value
  return out


_ABSENT = object()


class Mapping:
  """evaluateMappingRules and resolveSettlementAccount ('1930') as vi.fn()s."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.result: dict[str, Any] | Exception = mapping_result()
    self.calls: list[tuple[Any, ...]] = []

    async def evaluate(_session: Any, company_id: Any, transaction: Any, entity_type: Any, settlement: Any, vat_registered: Any) -> Any:
      self.calls.append((company_id, transaction, entity_type, settlement, vat_registered))
      if isinstance(self.result, Exception):
        raise self.result
      return self.result

    async def settlement(*_a: Any, **_k: Any) -> str:
      return "1930"

    monkeypatch.setattr(inbox_item_routes, "evaluate_mapping_rules", evaluate)
    monkeypatch.setattr(inbox_item_routes, "resolve_settlement_account", settlement)


@pytest.fixture
def mapping(monkeypatch: pytest.MonkeyPatch) -> Mapping:
  return Mapping(monkeypatch)


async def settings_row(session: AsyncSession, company: UUID, user: User, entity_type: str | None = "aktiebolag") -> None:
  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, user_id, entity_type, vat_registered) VALUES (:c, :u, :e, NULL)
      ON CONFLICT (company_id) DO UPDATE SET entity_type = EXCLUDED.entity_type, vat_registered = NULL
    """),
    {"c": company, "u": user.id, "e": entity_type},
  )


async def queue_rows(
  session: AsyncSession, company: UUID, user: User, *, tx: dict[str, Any] | None = None, entity_type: str | None = "aktiebolag", **item_columns: Any
) -> tuple[str, str]:
  """The item, its matched transaction and the company_settings row (the TS's queueRows)."""
  columns: dict[str, Any] = {"amount": Decimal(-21639), "description": "Elgiganten Aktiebolag K3667", **(tx or {})}
  from datetime import date

  columns.setdefault("tx_date", date(2026, 8, 4))
  async with replica(session):
    tx_id = str(await insert_transaction(session, company, user.id, **columns))
    item_id = str(await insert_inbox_item(session, company, user.id, matched_transaction_id=tx_id, **item_columns))
  await settings_row(session, company, user, entity_type)
  return item_id, tx_id


async def suggest(session: AsyncSession, company: UUID, user: User, item_id: str) -> Any:
  ctx, _, _ = make_ctx(session, company, user.id)
  return await route("POST", "/items/:id/suggest-booking")(make_request("POST", f"/items/{item_id}/suggest-booking", query={"_id": item_id}), ctx)


async def suggested(session: AsyncSession, company: UUID, user: User, item_id: str) -> dict[str, Any]:
  return body_of(await suggest(session, company, user, item_id))["data"]


class TestSuggestBooking:
  async def test_returns_401_without_a_context(self) -> None:
    response = await route("POST", "/items/:id/suggest-booking")(make_request("POST", "/items/i/suggest-booking", query={"_id": "i"}), None)
    assert response.status_code == 401

  async def test_returns_404_for_an_item_in_another_company(self, session: AsyncSession, company: UUID, user: User, mapping: Mapping) -> None:
    other_user = await insert_user(session)
    other = await insert_company(session, other_user)
    foreign = str(await insert_inbox_item(session, other, other_user))
    assert (await suggest(session, company, user, foreign)).status_code == 404

  async def test_proposes_nothing_once_the_item_is_already_booked(self, session: AsyncSession, company: UUID, user: User, mapping: Mapping) -> None:
    item_id, _ = await queue_rows(session, company, user, created_journal_entry_id=uuid4())
    data = await suggested(session, company, user, item_id)
    assert (data["source"], data["lines"]) == ("already_booked", [])
    assert mapping.calls == []

  async def test_proposes_nothing_when_the_item_became_a_supplier_invoice(self, session: AsyncSession, company: UUID, user: User, mapping: Mapping) -> None:
    item_id, _ = await queue_rows(session, company, user, created_supplier_invoice_id=uuid4())
    assert (await suggested(session, company, user, item_id))["source"] == "already_booked"

  async def test_says_so_honestly_when_nothing_is_matched_yet(self, session: AsyncSession, company: UUID, user: User, mapping: Mapping) -> None:
    item_id = str(await insert_inbox_item(session, company, user.id))
    data = await suggested(session, company, user, item_id)
    assert (data["source"], data["lines"]) == ("no_transaction", [])
    assert mapping.calls == []

  async def test_returns_balanced_lines_for_a_matched_transaction(self, session: AsyncSession, company: UUID, user: User, mapping: Mapping) -> None:
    item_id, _ = await queue_rows(session, company, user)
    data = await suggested(session, company, user, item_id)
    assert data["source"] == "booking_template"
    assert data["lines"]
    debit = sum(line["debit_amount"] or 0 for line in data["lines"])
    credit = sum(line["credit_amount"] or 0 for line in data["lines"])
    assert round((debit - credit) * 100) == 0

  async def test_books_on_the_day_the_money_moved_not_the_day_on_the_document(self, session: AsyncSession, company: UUID, user: User, mapping: Mapping) -> None:
    item_id, _ = await queue_rows(session, company, user)
    assert (await suggested(session, company, user, item_id))["entry_date"] == "2026-08-04"

  async def test_carries_the_review_flags_the_varfor_sa_har_fold_reads(self, session: AsyncSession, company: UUID, user: User, mapping: Mapping) -> None:
    mapping.result = mapping_result(confidence=0.55, requires_review=True, direction_mismatch=True, template_id=_ABSENT, rule={"rule_name": "Drivmedel"})
    item_id, _ = await queue_rows(session, company, user)
    data = await suggested(session, company, user, item_id)
    assert data["source"] == "mapping_rule"
    assert data["confidence"] == 0.55
    assert data["requires_review"] is True
    assert data["direction_mismatch"] is True
    assert data["rule_name"] == "Drivmedel"

  async def test_degrades_to_no_proposal_when_neither_side_of_the_mapping_resolves(
    self, session: AsyncSession, company: UUID, user: User, mapping: Mapping
  ) -> None:
    mapping.result = mapping_result(debit_account="", credit_account="")
    item_id, _ = await queue_rows(session, company, user)
    response = await suggest(session, company, user, item_id)
    assert response.status_code == 200
    data = body_of(response)["data"]
    assert (data["source"], data["lines"]) == ("no_mapping", [])

  async def test_still_hands_the_dialog_the_bank_amount_when_there_is_no_proposal(
    self, session: AsyncSession, company: UUID, user: User, mapping: Mapping
  ) -> None:
    mapping.result = mapping_result(debit_account="", credit_account="")
    item_id, _ = await queue_rows(session, company, user)
    data = await suggested(session, company, user, item_id)
    assert data["entry_date"] == "2026-08-04"
    assert data["transaction"] == {"amount_sek": -21639, "date": "2026-08-04"}
    assert data["fallback_lines"] == [
      {"account_number": "", "debit_amount": 21639, "credit_amount": 0, "description": ""},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 21639, "description": ""},
    ]

  async def test_builds_the_skeleton_from_the_sek_amount_on_a_withheld_foreign_proposal(
    self, session: AsyncSession, company: UUID, user: User, mapping: Mapping
  ) -> None:
    mapping.result = mapping_result(rule={"rule_name": "ACME"}, template_id=_ABSENT)
    foreign = {"amount": Decimal(-100), "amount_sek": Decimal(-1150), "currency": "EUR", "exchange_rate": Decimal("11.5")}
    item_id, _ = await queue_rows(session, company, user, tx=foreign)
    data = await suggested(session, company, user, item_id)
    assert data["source"] == "currency_unsupported"
    assert data["transaction"]["amount_sek"] == -1150
    assert data["fallback_lines"][0]["debit_amount"] == 1150
    assert data["fallback_lines"][1]["credit_amount"] == 1150

  async def test_degrades_rather_than_500s_when_the_mapping_engine_throws(self, session: AsyncSession, company: UUID, user: User, mapping: Mapping) -> None:
    mapping.result = RuntimeError("boom")
    item_id, _ = await queue_rows(session, company, user)
    response = await suggest(session, company, user, item_id)
    assert response.status_code == 200
    data = body_of(response)["data"]
    assert data["source"] == "no_mapping"
    assert data["fallback_lines"] == [
      {"account_number": "", "debit_amount": 21639, "credit_amount": 0, "description": ""},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 21639, "description": ""},
    ]

  async def test_proposes_nothing_when_the_bank_line_already_has_a_verifikat(self, session: AsyncSession, company: UUID, user: User, mapping: Mapping) -> None:
    item_id, _ = await queue_rows(session, company, user, tx={"journal_entry_id": uuid4()})
    data = await suggested(session, company, user, item_id)
    assert (data["source"], data["lines"]) == ("already_booked", [])
    assert mapping.calls == []

  async def test_tells_the_mapping_engine_which_entity_type_the_company_is(self, session: AsyncSession, company: UUID, user: User, mapping: Mapping) -> None:
    item_id, tx_id = await queue_rows(session, company, user, entity_type="aktiebolag")
    await suggest(session, company, user, item_id)
    company_id, transaction, entity_type, _, vat_registered = mapping.calls[0]
    assert (str(company_id), transaction["id"], entity_type, vat_registered) == (str(company), tx_id, "aktiebolag", None)

  async def test_resolves_the_form_from_companies_when_the_settings_row_has_none(self, session: AsyncSession, user: User, mapping: Mapping) -> None:
    from api.tests.tenancy.conftest import make_company

    company = await make_company(session, user, entity_type="enskild_firma")
    async with replica(session):
      tx_id = str(await insert_transaction(session, company, user.id, amount=Decimal(-21639)))
      item_id = str(await insert_inbox_item(session, company, user.id, matched_transaction_id=tx_id))
    await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
    await suggest(session, company, user, item_id)
    assert (mapping.calls[0][2], mapping.calls[0][4]) == ("enskild_firma", None)

  async def test_does_not_apply_the_settlement_account_a_second_time(self, session: AsyncSession, company: UUID, user: User, mapping: Mapping) -> None:
    mapping.result = mapping_result(debit_account="1930", credit_account="1931", template_id=_ABSENT, confidence=0.85)
    item_id, _ = await queue_rows(session, company, user)
    accounts = [line["account_number"] for line in (await suggested(session, company, user, item_id))["lines"]]
    assert "1930" in accounts and "1931" in accounts

  async def test_reports_the_engine_placeholder_as_no_proposal_not_as_an_answer(
    self, session: AsyncSession, company: UUID, user: User, mapping: Mapping
  ) -> None:
    mapping.result = mapping_result(rule=None, template_id=_ABSENT, debit_account="6991", confidence=0.1, requires_review=True)
    item_id, _ = await queue_rows(session, company, user)
    data = await suggested(session, company, user, item_id)
    assert (data["source"], data["lines"]) == ("no_mapping", [])

  async def test_calls_a_learned_counterparty_match_what_it_is(self, session: AsyncSession, company: UUID, user: User, mapping: Mapping) -> None:
    mapping.result = mapping_result(rule=None, template_id=_ABSENT, confidence=0.85)
    item_id, _ = await queue_rows(session, company, user)
    assert (await suggested(session, company, user, item_id))["source"] == "counterparty_template"

  async def test_carries_each_lines_dimensions_bag_as_the_booking_would_post_it(
    self, session: AsyncSession, company: UUID, user: User, mapping: Mapping
  ) -> None:
    mapping.result = mapping_result(
      rule=None,
      template_id=_ABSENT,
      all_lines_complete=True,
      vat_lines=[
        {"account_number": "2641", "debit_amount": 4327.8, "credit_amount": 0, "description": "Ingående moms"},
        {"account_number": "5410", "debit_amount": 17311.2, "credit_amount": 0, "description": "", "business_line": True, "dimensions": {"6": "P001"}},
      ],
    )
    item_id, _ = await queue_rows(session, company, user)
    lines = {line["account_number"]: line for line in (await suggested(session, company, user, item_id))["lines"]}
    assert lines["5410"]["dimensions"] == {"6": "P001"}
    assert "dimensions" not in lines["2641"]
    assert "dimensions" not in lines["1930"]

  async def test_withholds_a_rule_branch_proposal_on_a_foreign_currency_row(self, session: AsyncSession, company: UUID, user: User, mapping: Mapping) -> None:
    mapping.result = mapping_result(rule={"rule_name": "ACME"}, template_id=_ABSENT)
    foreign = {"amount": Decimal(-100), "amount_sek": Decimal(-1150), "currency": "EUR", "exchange_rate": Decimal("11.5")}
    item_id, _ = await queue_rows(session, company, user, tx=foreign)
    data = await suggested(session, company, user, item_id)
    assert (data["source"], data["lines"]) == ("currency_unsupported", [])

  async def test_still_proposes_on_a_foreign_row_when_the_match_came_from_the_konteringskarta(
    self, session: AsyncSession, company: UUID, user: User, mapping: Mapping
  ) -> None:
    mapping.result = mapping_result(rule=None, template_id=_ABSENT, confidence=0.85)
    foreign = {"amount": Decimal(-100), "amount_sek": Decimal(-1150), "currency": "EUR", "exchange_rate": Decimal("11.5")}
    item_id, _ = await queue_rows(session, company, user, tx=foreign)
    data = await suggested(session, company, user, item_id)
    assert data["source"] == "counterparty_template"
    assert data["lines"]

  async def test_reports_a_database_failure_as_a_failure_not_as_a_missing_document(
    self, session: AsyncSession, company: UUID, user: User, mapping: Mapping
  ) -> None:
    item_id, _ = await queue_rows(session, company, user)
    await session.execute(text("ALTER TABLE invoice_inbox_items RENAME COLUMN created_journal_entry_id TO created_journal_entry_id_gone"))
    try:
      assert (await suggest(session, company, user, item_id)).status_code == 500
    finally:
      await session.execute(text("ALTER TABLE invoice_inbox_items RENAME COLUMN created_journal_entry_id_gone TO created_journal_entry_id"))

  async def test_scopes_every_read_to_the_company(self, session: AsyncSession, company: UUID, user: User, mapping: Mapping) -> None:
    # The TS counted the `.eq('company_id', ...)` calls; here a transaction of another company matched to the item
    # (an inconsistent row) is not read: the route answers 404 instead of proposing from it.
    other_user = await insert_user(session)
    other = await insert_company(session, other_user)
    async with replica(session):
      foreign_tx = str(await insert_transaction(session, other, other_user, amount=Decimal(-100)))
      item_id = str(await insert_inbox_item(session, company, user.id, matched_transaction_id=foreign_tx))
    response = await suggest(session, company, user, item_id)
    assert response.status_code == 404
    assert mapping.calls == []

  async def test_never_writes(self, session: AsyncSession, company: UUID, user: User, mapping: Mapping) -> None:
    item_id, tx_id = await queue_rows(session, company, user)
    before = (await fetch_row(session, "invoice_inbox_items", item_id), await fetch_row(session, "transactions", tx_id))
    await suggest(session, company, user, item_id)
    assert (await fetch_row(session, "invoice_inbox_items", item_id), await fetch_row(session, "transactions", tx_id)) == before
