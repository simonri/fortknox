"""Ports of book-direct-route.test.ts (18 cases) and suggest-booking.test.ts (24 cases)
(src/extensions/general/invoice-inbox/__tests__).

The TS mocked createJournalEntry and linkToJournalEntry (book-direct) and evaluateMappingRules and
resolveSettlementAccount (suggest-booking); here the same seams are monkeypatched on the route module and every row a
queued result stood for is a row the case inserts. A booking whose faked verifikat id must land in an FK column runs
with FK enforcement off (`replica`), as the TS's queued `{ id: 'je-1' }` pointed at nothing real.
"""

import json
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.supplier_invoices import inbox_item_routes
from api.tests.banking.conftest import insert_document, insert_inbox_item, insert_transaction, replica
from api.tests.fixtures.pg import insert_company, insert_user
from api.tests.purchasing.conftest import fetch_row
from api.tests.purchasing.inbox_harness import body_of, make_ctx, make_request, route
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PERIOD_UUID = "00000000-0000-4000-8000-000000000010"

VALID_BODY: dict[str, Any] = {
  "fiscal_period_id": PERIOD_UUID,
  "entry_date": "2026-05-14",
  "description": "Kvitto från Spotify",
  "lines": [
    {"account_number": "6540", "debit_amount": 79.2, "credit_amount": 0},
    {"account_number": "2641", "debit_amount": 19.8, "credit_amount": 0},
    {"account_number": "1930", "debit_amount": 0, "credit_amount": 99},
  ],
}

WA_CONTEXT = {
  "channel": "whatsapp",
  "caption": "Kvitto lunch",
  "representation": {
    "participants": [{"name": "Anna Berg", "company": "Volvo"}, {"name": "Jakob W", "company": None}],
    "purpose": "uppföljning av avtal",
    "event_date": None,
    "raw_answer": "Anna Berg Volvo och jag, uppföljning av avtal",
    "answered_at": "2026-08-01T12:00:00Z",
  },
}


class Engine:
  """createJournalEntry and linkToJournalEntry as vi.fn()s."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.entry_id = str(uuid4())
    self.entries: list[tuple[Any, Any, dict[str, Any]]] = []
    self.links: list[tuple[Any, Any, Any]] = []

    async def create_journal_entry(_session: Any, company_id: Any, user_id: Any, input_: dict[str, Any], *_a: Any, **_k: Any) -> dict[str, Any]:
      self.entries.append((company_id, user_id, input_))
      return {"id": self.entry_id, "voucher_series": "A", "voucher_number": 42}

    async def link_to_journal_entry(_session: Any, company_id: Any, document_id: Any, journal_entry_id: Any, link_basis: Any) -> dict[str, Any]:
      assert link_basis == {"link_basis": "user_created", "link_evidence": None}
      self.links.append((company_id, document_id, journal_entry_id))
      return {"id": document_id}

    monkeypatch.setattr(inbox_item_routes.engine, "create_journal_entry", create_journal_entry)
    monkeypatch.setattr(inbox_item_routes, "link_to_journal_entry", link_to_journal_entry)


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> Engine:
  return Engine(monkeypatch)


async def item(session: AsyncSession, company: UUID, user: User, *, channel_context: dict[str, Any] | None = None, **columns: Any) -> str:
  """An inbox item; one with a channel context came in over WhatsApp."""
  if channel_context is not None:
    columns.setdefault("source", "whatsapp")
  item_id = str(await insert_inbox_item(session, company, user.id, **columns))
  if channel_context is not None:
    await session.execute(
      text("UPDATE invoice_inbox_items SET channel_context = CAST(:cc AS jsonb) WHERE id = :id"), {"cc": json.dumps(channel_context), "id": item_id}
    )
  return item_id


async def book(session: AsyncSession, company: UUID, user: User, item_id: str, body: Any) -> Any:
  ctx, _, _ = make_ctx(session, company, user.id)
  async with replica(session):
    return await route("POST", "/items/:id/book-direct")(make_request("POST", f"/items/{item_id}/book-direct", body, query={"_id": item_id}), ctx)


# ── book-direct-route.test.ts ────────────────────────────────────────────────────────────────────────────────────


class TestBookDirect:
  async def test_returns_401_when_no_context(self) -> None:
    response = await route("POST", "/items/:id/book-direct")(make_request("POST", "/items/i/book-direct", VALID_BODY, query={"_id": "i"}), None)
    assert response.status_code == 401

  async def test_returns_400_when_body_is_invalid(self, session: AsyncSession, company: UUID, user: User, engine: Engine) -> None:
    response = await book(session, company, user, str(uuid4()), {"fiscal_period_id": "not-a-uuid"})
    assert response.status_code == 400

  async def test_returns_404_when_inbox_item_not_found(self, session: AsyncSession, company: UUID, user: User, engine: Engine) -> None:
    assert (await book(session, company, user, str(uuid4()), VALID_BODY)).status_code == 404

  async def test_returns_409_when_item_already_linked_to_a_supplier_invoice(self, session: AsyncSession, company: UUID, user: User, engine: Engine) -> None:
    async with replica(session):
      i1 = await item(session, company, user, created_supplier_invoice_id=uuid4())
    assert (await book(session, company, user, i1, VALID_BODY)).status_code == 409

  async def test_returns_409_when_item_already_has_a_journal_entry(self, session: AsyncSession, company: UUID, user: User, engine: Engine) -> None:
    async with replica(session):
      i1 = await item(session, company, user, created_journal_entry_id=uuid4())
    assert (await book(session, company, user, i1, VALID_BODY)).status_code == 409

  async def test_books_a_standalone_entry_and_links_the_document(self, session: AsyncSession, company: UUID, user: User, engine: Engine) -> None:
    doc1 = str(await insert_document(session, company, user.id))
    i1 = await item(session, company, user, document_id=doc1)
    response = await book(session, company, user, i1, VALID_BODY)
    assert response.status_code == 200
    data = body_of(response)["data"]
    assert data["journal_entry"]["id"] == engine.entry_id
    assert data["transaction_id"] is None
    assert len(engine.entries) == 1
    company_id, user_id, input_ = engine.entries[0]
    assert (str(company_id), str(user_id)) == (str(company), str(user.id))
    assert (input_["source_type"], input_["fiscal_period_id"]) == ("inbox_item", PERIOD_UUID)
    assert [(str(c), d, j) for c, d, j in engine.links] == [(str(company), doc1, engine.entry_id)]
    assert str((await fetch_row(session, "invoice_inbox_items", i1))["created_journal_entry_id"]) == engine.entry_id

  async def test_posts_each_line_with_its_own_dimensions_bag(self, session: AsyncSession, company: UUID, user: User, engine: Engine) -> None:
    i1 = await item(session, company, user)
    lines = [
      {"account_number": "6540", "debit_amount": 79.2, "credit_amount": 0, "dimensions": {"1": "KS01", "6": "P001"}},
      {"account_number": "2641", "debit_amount": 19.8, "credit_amount": 0},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 99},
    ]
    response = await book(session, company, user, i1, {**VALID_BODY, "lines": lines})
    assert response.status_code == 200
    assert [line.get("dimensions") for line in engine.entries[0][2]["lines"]] == [{"1": "KS01", "6": "P001"}, None, None]

  async def test_rejects_a_malformed_line_dimensions_bag_with_400_before_booking(
    self, session: AsyncSession, company: UUID, user: User, engine: Engine
  ) -> None:
    lines = [
      {"account_number": "6540", "debit_amount": 99, "credit_amount": 0, "dimensions": {"projekt": "P001"}},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 99},
    ]
    response = await book(session, company, user, str(uuid4()), {**VALID_BODY, "lines": lines})
    assert response.status_code == 400
    assert engine.entries == []

  async def test_returns_404_when_transaction_id_is_provided_but_not_found(self, session: AsyncSession, company: UUID, user: User, engine: Engine) -> None:
    i1 = await item(session, company, user)
    response = await book(session, company, user, i1, {**VALID_BODY, "transaction_id": str(uuid4())})
    assert response.status_code == 404
    assert engine.entries == []

  async def test_returns_409_when_transaction_is_already_booked(self, session: AsyncSession, company: UUID, user: User, engine: Engine) -> None:
    i1 = await item(session, company, user)
    async with replica(session):
      tx1 = str(await insert_transaction(session, company, user.id, journal_entry_id=uuid4()))
    response = await book(session, company, user, i1, {**VALID_BODY, "transaction_id": tx1})
    assert response.status_code == 409
    assert engine.entries == []

  async def test_defaults_notes_to_the_rendered_channel_context_when_the_request_sends_none(
    self, session: AsyncSession, company: UUID, user: User, engine: Engine
  ) -> None:
    i1 = await item(session, company, user, document_id=str(await insert_document(session, company, user.id)), channel_context=WA_CONTEXT)
    assert (await book(session, company, user, i1, VALID_BODY)).status_code == 200
    assert engine.entries[0][2]["notes"] == "Representation: Anna Berg (Volvo), Jakob W · Syfte: uppföljning av avtal"

  async def test_lets_caller_supplied_notes_win_over_the_channel_context(self, session: AsyncSession, company: UUID, user: User, engine: Engine) -> None:
    i1 = await item(session, company, user, channel_context=WA_CONTEXT)
    assert (await book(session, company, user, i1, {**VALID_BODY, "notes": "Min egen anteckning"})).status_code == 200
    assert engine.entries[0][2]["notes"] == "Min egen anteckning"

  async def test_honors_an_explicitly_cleared_notes_field_instead_of_resurrecting_the_chat_context(
    self, session: AsyncSession, company: UUID, user: User, engine: Engine
  ) -> None:
    i1 = await item(session, company, user, channel_context=WA_CONTEXT)
    assert (await book(session, company, user, i1, {**VALID_BODY, "notes": ""})).status_code == 200
    assert "notes" not in engine.entries[0][2]

  async def test_treats_a_whitespace_only_notes_value_as_cleared(self, session: AsyncSession, company: UUID, user: User, engine: Engine) -> None:
    i1 = await item(session, company, user, channel_context=WA_CONTEXT)
    assert (await book(session, company, user, i1, {**VALID_BODY, "notes": "   "})).status_code == 200
    assert "notes" not in engine.entries[0][2]

  async def test_never_defaults_an_unreviewed_caption_onto_the_verifikat(self, session: AsyncSession, company: UUID, user: User, engine: Engine) -> None:
    i1 = await item(session, company, user, channel_context={"channel": "whatsapp", "caption": "kvittot från igår, Annas sjukbesök, hon betalade"})
    assert (await book(session, company, user, i1, VALID_BODY)).status_code == 200
    assert "notes" not in engine.entries[0][2]

  async def test_leaves_notes_undefined_when_the_item_has_no_channel_context(self, session: AsyncSession, company: UUID, user: User, engine: Engine) -> None:
    i1 = await item(session, company, user, document_id=str(await insert_document(session, company, user.id)))
    assert (await book(session, company, user, i1, VALID_BODY)).status_code == 200
    assert "notes" not in engine.entries[0][2]

  async def test_books_with_transaction_link_source_type_bank_transaction_source_id_transaction_id(
    self, session: AsyncSession, company: UUID, user: User, engine: Engine
  ) -> None:
    i1 = await item(session, company, user, document_id=str(await insert_document(session, company, user.id)))
    tx1 = str(await insert_transaction(session, company, user.id, amount=-99))
    response = await book(session, company, user, i1, {**VALID_BODY, "transaction_id": tx1})
    assert response.status_code == 200
    assert body_of(response)["data"]["transaction_id"] == tx1
    input_ = engine.entries[0][2]
    assert (input_["source_type"], input_["source_id"]) == ("bank_transaction", tx1)
    context = input_["bank_booking_context"][0]
    assert {k: context[k] for k in ("transaction_id", "cash_account_id", "currency", "settlement_account")} == {
      "transaction_id": tx1,
      "cash_account_id": None,
      "currency": "SEK",
      "settlement_account": "1930",
    }
    assert context["amount"] == -99
    booked = await fetch_row(session, "transactions", tx1)
    assert (str(booked["journal_entry_id"]), booked["is_business"], booked["category"]) == (engine.entry_id, True, "uncategorized")

  async def test_keeps_an_existing_match_when_the_caller_omits_transaction_id(self, session: AsyncSession, company: UUID, user: User, engine: Engine) -> None:
    tx1 = str(await insert_transaction(session, company, user.id, amount=-99))
    i1 = await item(session, company, user, document_id=str(await insert_document(session, company, user.id)), matched_transaction_id=tx1)
    response = await book(session, company, user, i1, VALID_BODY)
    assert response.status_code == 200
    input_ = engine.entries[0][2]
    assert input_["source_type"] == "inbox_item"
    context = input_["bank_booking_context"][0]
    assert (context["transaction_id"], context["cash_account_id"], context["amount"], context["currency"], context["settlement_account"]) == (
      tx1,
      None,
      -99,
      "SEK",
      "1930",
    )
    # The preserved match must also be BOOKED, and the match kept on the item.
    assert str((await fetch_row(session, "transactions", tx1))["journal_entry_id"]) == engine.entry_id
    assert str((await fetch_row(session, "invoice_inbox_items", i1))["matched_transaction_id"]) == tx1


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
