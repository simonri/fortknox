"""Ports of the invoice-inbox item route suites (src/extensions/general/invoice-inbox/__tests__): items-enrichment
(23 cases at f55bc8614), match-transaction (8 at
f55bc8614), fields-patch-merge (9), purchases-route (8 at f55bc8614) and inbound-history-route
(6 at f55bc8614, the it.each rows parametrized).

The TS queued Supabase rows; here a queued row is a row the case inserts, and the handlers run on the test session.
The seams the TS vi.mock'd (the inbox-underlag resolvers, the purchases predicate) are monkeypatched on the module the
route calls them through.
"""

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.documents import inbox_bank_match
from api.documents.inbox_bank_match import bank_match_source_key
from api.models.user import User
from api.supplier_invoices import inbox_item_routes
from api.tests.banking.conftest import insert_document, insert_inbox_item, insert_transaction, replica
from api.tests.fixtures.pg import insert_company, insert_user
from api.tests.purchasing.conftest import fetch_row
from api.tests.purchasing.inbox_harness import body_of, make_ctx, make_request, route
from api.transactions import inbox_underlag
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Underlag:
  """resolveBookedJournalEntryIds / resolveUnderlagAnchoring as vi.fn()s: empty maps unless a case says otherwise."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.booked: dict[str, str] = {}
    self.anchoring: dict[str, dict[str, Any]] = {}
    self.booked_calls: list[list[str]] = []
    self.anchoring_calls: list[list[dict[str, Any]]] = []

    async def booked(_session: Any, company_id: Any, tx_ids: list[str]) -> dict[str, str]:
      self.booked_calls.append(list(tx_ids))
      return self.booked

    async def anchoring(_session: Any, company_id: Any, items: list[dict[str, Any]]) -> dict[str, Any]:
      self.anchoring_calls.append(list(items))
      return self.anchoring

    monkeypatch.setattr(inbox_underlag, "resolve_booked_journal_entry_ids", booked)
    monkeypatch.setattr(inbox_underlag, "resolve_underlag_anchoring", anchoring)


@pytest.fixture
def underlag(monkeypatch: pytest.MonkeyPatch) -> Underlag:
  return Underlag(monkeypatch)


def verdicts(entries: dict[str, str]) -> dict[str, dict[str, Any]]:
  return {item_id: {"status": status, "document_journal_entry_id": None} for item_id, status in entries.items()}


async def tx(session: AsyncSession, company: UUID, user: User, **columns: Any) -> str:
  return str(await insert_transaction(session, company, user.id, **columns))


async def doc(session: AsyncSession, company: UUID, user: User) -> str:
  return str(await insert_document(session, company, user.id))


async def item(session: AsyncSession, company: UUID, user: User, **columns: Any) -> str:
  return str(await insert_inbox_item(session, company, user.id, **columns))


# ── items-enrichment.test.ts ─────────────────────────────────────────────────────────────────────────────────────


EMPTY_READING: dict[str, Any] = {"documentKind": None, "supplier": {"name": None}, "invoice": {}, "totals": {"total": None}, "lineItems": []}


async def stamped_doc(session: AsyncSession, company: UUID, user: User, stamp: str) -> str:
  doc_id = await doc(session, company, user)
  await session.execute(text("UPDATE document_attachments SET extraction_model = :m WHERE id = :id"), {"m": stamp, "id": doc_id})
  return doc_id


async def proposed(session: AsyncSession, company: UUID, user: User, reading: dict[str, Any], tx_id: str, basis: str, level: str) -> str:
  """An open item with a standing bank match proposal for `tx_id`."""
  doc_id = await doc(session, company, user)
  key = bank_match_source_key({"extracted_data": reading, "document_id": doc_id, "kind_hint": None, "matched_supplier_id": None})
  return await item(
    session,
    company,
    user,
    document_id=doc_id,
    extracted_data=json.dumps(reading),
    bank_match_transaction_id=tx_id,
    bank_match_basis=basis,
    bank_match_evidence_level=level,
    bank_match_source_key=key,
  )


async def seed_items(session: AsyncSession, company: UUID, user: User, count: int, source: str = "upload", *, booked: bool = False) -> None:
  """`count` items, the first the newest."""
  async with replica(session):
    await session.execute(
      text("""
        INSERT INTO invoice_inbox_items (id, company_id, user_id, status, source, extracted_data, created_at, created_journal_entry_id, email_subject)
        SELECT gen_random_uuid(), :c, :u, 'received', :s, '{}'::jsonb, now() - make_interval(secs => i), CASE WHEN :b THEN gen_random_uuid() END, 'item-' || i
          FROM generate_series(0, :n - 1) AS i
      """),
      {"c": company, "u": user.id, "s": source, "b": booked, "n": count},
    )


async def list_data(session: AsyncSession, company: UUID, user: User, query: dict[str, str] | None = None) -> dict[str, Any]:
  ctx, _, _ = make_ctx(session, company, user.id)
  response = await route("GET", "/items")(make_request("GET", "/items", query=query), ctx)
  assert response.status_code == 200
  return body_of(response)["data"]


class TestListItems:
  async def test_returns_500_when_the_list_query_fails(self, session: AsyncSession, company: UUID, user: User, underlag: Underlag) -> None:
    ctx, _, _ = make_ctx(session, company, user.id)
    # A SELECT cannot be refused by a trigger: a column the list names that the table lost is the real failure.
    await session.execute(text("ALTER TABLE invoice_inbox_items RENAME COLUMN kind_hint TO kind_hint_gone"))
    try:
      assert (await route("GET", "/items")(make_request("GET", "/items"), ctx)).status_code == 500
    finally:
      await session.execute(text("ALTER TABLE invoice_inbox_items RENAME COLUMN kind_hint_gone TO kind_hint"))

  async def test_derives_the_verifikat_and_the_per_item_underlag_status_for_matched_unstamped_items(
    self, session: AsyncSession, company: UUID, user: User, underlag: Underlag
  ) -> None:
    tx1 = await tx(session, company, user)
    tx2 = await tx(session, company, user)
    tx_open = await tx(session, company, user)
    docs = [await doc(session, company, user) for _ in range(5)]
    je1, je2 = str(uuid4()), str(uuid4())
    async with replica(session):
      ids = {
        "anchored": await item(session, company, user, matched_transaction_id=tx1, document_id=docs[0]),
        "unlinked": await item(session, company, user, matched_transaction_id=tx1, document_id=docs[1]),
        "elsewhere": await item(session, company, user, matched_transaction_id=tx2, document_id=docs[2]),
        "unbooked": await item(session, company, user, matched_transaction_id=tx_open, document_id=docs[3]),
        "stamped": await item(session, company, user, matched_transaction_id=tx1, created_journal_entry_id=je1),
        "unmatched": await item(session, company, user, document_id=docs[4]),
      }
    underlag.booked = {tx1: je1, tx2: je2}
    underlag.anchoring = verdicts({ids["anchored"]: "anchored", ids["unlinked"]: "unlinked", ids["elsewhere"]: "anchored_elsewhere"})

    ctx, _, _ = make_ctx(session, company, user.id)
    response = await route("GET", "/items")(make_request("GET", "/items"), ctx)
    assert response.status_code == 200
    data = body_of(response)["data"]
    # The Dokument section is closed for this company (ARKIV_COMPANY_IDS unset), so the routed line gets no link.
    assert data["arkiv_section"] is False
    by_id = {i["id"]: i for i in data["items"]}
    pick = lambda key: {k: by_id[ids[key]][k] for k in ("matched_transaction_journal_entry_id", "underlag_status")}  # noqa: E731
    assert pick("anchored") == {"matched_transaction_journal_entry_id": je1, "underlag_status": "anchored"}
    assert pick("unlinked") == {"matched_transaction_journal_entry_id": je1, "underlag_status": "unlinked"}
    assert pick("elsewhere") == {"matched_transaction_journal_entry_id": je2, "underlag_status": "anchored_elsewhere"}
    assert pick("unbooked") == {"matched_transaction_journal_entry_id": None, "underlag_status": None}
    # A stamped item is booked by its own column; the derived fields say nothing more about it.
    assert by_id[ids["stamped"]]["underlag_status"] is None
    assert pick("unmatched") == {"matched_transaction_journal_entry_id": None, "underlag_status": None}

    # Only the unstamped matched transactions are resolved, once, and only the items on booked ones go to the
    # anchoring read (the list is newest first, so the order is the insert order reversed).
    assert len(underlag.booked_calls) == 1
    assert sorted(underlag.booked_calls[0]) == sorted([tx1, tx2, tx_open])
    assert sorted(underlag.anchoring_calls[0], key=lambda r: r["id"]) == sorted(
      [
        {"id": ids["anchored"], "document_id": docs[0], "journalEntryId": je1},
        {"id": ids["unlinked"], "document_id": docs[1], "journalEntryId": je1},
        {"id": ids["elsewhere"], "document_id": docs[2], "journalEntryId": je2},
      ],
      key=lambda r: r["id"],
    )

  async def test_shows_the_documents_own_reading_for_an_item_routed_in_before_it_landed_and_drops_the_not_read_flag(
    self, session: AsyncSession, company: UUID, user: User, underlag: Underlag
  ) -> None:
    doc_r, doc_x = await doc(session, company, user), await doc(session, company, user)
    await session.execute(
      text("UPDATE document_attachments SET extracted_data = CAST(:d AS jsonb) WHERE id = :id"),
      {"d": '{"documentKind": "receipt", "totals": {"total": 220}}', "id": doc_r},
    )
    routed = await item(session, company, user, document_id=doc_r, extraction_skipped=True)
    bare = await item(session, company, user, document_id=doc_x, extraction_skipped=True)
    ctx, _, _ = make_ctx(session, company, user.id)
    by_id = {i["id"]: i for i in body_of(await route("GET", "/items")(make_request("GET", "/items"), ctx))["data"]["items"]}
    assert by_id[routed]["extracted_data"]["documentKind"] == "receipt"
    assert by_id[routed]["extraction_skipped"] is False
    assert (by_id[bare]["extracted_data"], by_id[bare]["extraction_skipped"]) == (None, True)

  async def test_says_when_the_sweep_reads_an_item_again_that_the_ai_provider_could_not_take(
    self, session: AsyncSession, company: UUID, user: User, underlag: Underlag
  ) -> None:
    empty = json.dumps(EMPTY_READING)
    stamps = {
      "outage": "failed:provider_unavailable",
      "retried": "failed:provider_unavailable:2",
      "given-up": "failed:provider_unavailable:3",
      "unreadable": "failed:no_raw_text",
      "old": "failed:provider_unavailable",
    }
    ids = {
      name: await item(session, company, user, document_id=await stamped_doc(session, company, user, stamp), extracted_data=empty)
      for name, stamp in stamps.items()
    }
    # Outside the sweep's window (Python-only here; provider-retry.test.ts holds the TS cases).
    await session.execute(text("UPDATE invoice_inbox_items SET created_at = now() - interval '15 days' WHERE id = :id"), {"id": ids["old"]})
    read = json.dumps({**EMPTY_READING, "totals": {"total": 99}})
    outage = stamps["outage"]
    ids["read"] = await item(session, company, user, document_id=await stamped_doc(session, company, user, outage), extracted_data=read)
    async with replica(session):
      ids["booked"] = await item(
        session, company, user, document_id=await stamped_doc(session, company, user, outage), extracted_data=empty, created_journal_entry_id=uuid4()
      )
    by_id = {i["id"]: i for i in (await list_data(session, company, user))["items"]}
    # Nothing read or booked is asked about, though those documents carry the stamp too.
    assert {name: by_id[item_id]["reading_retry"] for name, item_id in ids.items()} == {
      "outage": "scheduled",
      "retried": "scheduled_later",
      "given-up": "exhausted",
      "unreadable": None,
      "old": "exhausted",
      "read": None,
      "booked": None,
    }
    # The empty reading stays the item's: only a null one is stood in for.
    assert by_id[ids["outage"]]["extracted_data"] == EMPTY_READING

  async def test_carries_the_vendors_stored_icon_resolved_from_the_supplier_as_read_and_the_sender(
    self, session: AsyncSession, company: UUID, user: User, underlag: Underlag, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    telia = await item(session, company, user, extracted_data='{"supplier": {"name": " Telia Sverige AB "}}', email_from="faktura@telia.se")
    unknown = await item(session, company, user, email_subject="Kvitto")
    icon = "https://db.example/storage/v1/object/public/logos/vendor-icons/abc.png"
    asked: list[dict[str, Any]] = []

    async def urls(refs: list[dict[str, Any]], **_: Any) -> dict[str, str]:
      asked.extend(refs)
      return {telia: icon}

    monkeypatch.setattr(inbox_item_routes.vendor_logos, "vendor_logo_urls", urls)
    by_id = {i["id"]: i for i in (await list_data(session, company, user))["items"]}
    assert sorted(asked, key=lambda r: r["name"]) == [
      {"key": unknown, "name": "Kvitto", "emails": [None]},
      {"key": telia, "name": "Telia Sverige AB", "emails": ["faktura@telia.se"]},
    ]
    assert (by_id[telia]["logo_url"], by_id[unknown]["logo_url"]) == (icon, None)

  async def test_carries_the_bank_row_each_open_item_looks_already_paid_by_read_for_the_whole_list_at_once(
    self, session: AsyncSession, company: UUID, user: User, underlag: Underlag, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    reading = {
      "documentKind": "supplier_invoice",
      "supplier": {"name": "Leverantören AB"},
      "invoice": {"dueDate": "2026-10-15", "currency": "SEK"},
      "totals": {"total": 1250},
    }
    row = {"amount": -1250, "tx_date": date(2026, 10, 3), "merchant_name": "LEVERANTOREN", "description": "Betalning"}
    tx_a, tx_b = await tx(session, company, user, **row), await tx(session, company, user, **row)
    async with replica(session):
      await session.execute(text("UPDATE transactions SET journal_entry_id = gen_random_uuid() WHERE id = :id"), {"id": tx_b})
    a = await proposed(session, company, user, reading, tx_a, "rule_ocr_reference", "exakt")
    b = await proposed(session, company, user, reading, tx_b, "rule_ocr_reference", "exakt")
    c = await item(session, company, user, extracted_data=json.dumps(reading))

    reads: list[int] = []
    real = inbox_bank_match.read_inbox_bank_matches

    async def counted(s: Any, company_id: UUID, rows: Any) -> Any:
      reads.append(len(rows))
      return await real(s, company_id, rows)

    monkeypatch.setattr(inbox_bank_match, "read_inbox_bank_matches", counted)
    by_id = {i["id"]: i for i in (await list_data(session, company, user))["items"]}
    match = by_id[a]["bank_match"]
    assert (match["transaction_id"], match["amount"], match["basis"], match["evidence_level"]) == (tx_a, -1250, "rule_ocr_reference", "exakt")
    # Booked since the proposal was written: the list says nothing.
    assert by_id[b]["bank_match"] is None
    assert by_id[c]["bank_match"] is None
    # One read for the page, never one per row.
    assert reads == [3]

  async def test_still_answers_the_list_when_the_bank_rows_cannot_be_read_without_proposals(
    self, session: AsyncSession, company: UUID, user: User, underlag: Underlag
  ) -> None:
    reading = {"documentKind": "receipt", "supplier": {"name": "Clas Ohlson"}, "totals": {"total": 499}}
    await proposed(session, company, user, reading, await tx(session, company, user, amount=-499), "rule_amount_date", "trolig")

    # The columns only the bank row read names.
    await session.execute(text("ALTER TABLE transactions RENAME COLUMN merchant_name TO merchant_name_gone"))
    try:
      [only] = (await list_data(session, company, user))["items"]
    finally:
      await session.execute(text("ALTER TABLE transactions RENAME COLUMN merchant_name_gone TO merchant_name"))
    assert only["bank_match"] is None

  async def test_returns_every_item_past_1000_without_a_limit(self, session: AsyncSession, company: UUID, user: User, underlag: Underlag) -> None:
    # The old cap of 500 hid open underlag behind booked items.
    await seed_items(session, company, user, 1001)
    data = await list_data(session, company, user)
    assert data["count"] == len(data["items"]) == 1001
    assert [i["email_subject"] for i in data["items"][:2]] == ["item-0", "item-1"]

  async def test_answers_scope_inbox_with_what_the_inkorg_shows_and_the_doors_the_handled_items_came_through(
    self, session: AsyncSession, company: UUID, user: User, underlag: Underlag
  ) -> None:
    opened = await item(session, company, user, source="upload", extracted_data="{}")
    await seed_items(session, company, user, 30, "peppol", booked=True)
    data = await list_data(session, company, user, {"scope": "inbox"})
    assert [i["id"] for i in data["items"]] == [opened]
    assert data["count"] == 1
    # The Peppol door stays listed although everything that came through it is booked.
    assert {"upload", "peppol"} <= set(data["doors"])

  async def test_still_answers_a_small_explicit_limit_with_the_newest_items_only(
    self, session: AsyncSession, company: UUID, user: User, underlag: Underlag
  ) -> None:
    await seed_items(session, company, user, 300)
    items = (await list_data(session, company, user, {"limit": "100"}))["items"]
    assert len(items) == 100
    assert items[0]["email_subject"] == "item-0"

  async def test_reports_unknown_never_booked_on_a_guess_when_the_anchoring_read_could_not_classify_the_item(
    self, session: AsyncSession, company: UUID, user: User, underlag: Underlag
  ) -> None:
    tx1 = await tx(session, company, user)
    await item(session, company, user, matched_transaction_id=tx1, document_id=await doc(session, company, user))
    je1 = str(uuid4())
    underlag.booked = {tx1: je1}
    ctx, _, _ = make_ctx(session, company, user.id)
    first = body_of(await route("GET", "/items")(make_request("GET", "/items"), ctx))["data"]["items"][0]
    assert (first["matched_transaction_journal_entry_id"], first["underlag_status"]) == (je1, "unknown")


class TestGetItem:
  def req(self, item_id: str | None = None) -> Any:
    return make_request("GET", f"/items/{item_id or 'x'}", query={"_id": item_id} if item_id else None)

  async def test_returns_400_without_an_id(self, session: AsyncSession, company: UUID, user: User) -> None:
    ctx, _, _ = make_ctx(session, company, user.id)
    assert (await route("GET", "/items/:id")(self.req(), ctx)).status_code == 400

  async def test_a_missing_item_is_postgrests_single_row_error(self, session: AsyncSession, company: UUID, user: User) -> None:
    # The TS case queued `{ data: null }` and saw 404; `.single()` on no row is PGRST116, an error, so the real route
    # answers 500 with PostgREST's message (the 404 branch is unreachable; see FOLLOWUPS).
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await route("GET", "/items/:id")(self.req(str(uuid4())), ctx)
    assert response.status_code == 500
    assert body_of(response) == {"error": "JSON object requested, multiple (or no) rows returned"}

  async def test_derives_the_verifikat_and_underlag_status_for_a_matched_unstamped_item(
    self, session: AsyncSession, company: UUID, user: User, underlag: Underlag
  ) -> None:
    tx1, doc_a = await tx(session, company, user), await doc(session, company, user)
    i1 = await item(session, company, user, matched_transaction_id=tx1, document_id=doc_a)
    je1 = str(uuid4())
    underlag.booked = {tx1: je1}
    underlag.anchoring = verdicts({i1: "anchored_elsewhere"})
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await route("GET", "/items/:id")(self.req(i1), ctx)
    assert response.status_code == 200
    data = body_of(response)["data"]
    assert (data["id"], data["matched_transaction_journal_entry_id"], data["underlag_status"]) == (i1, je1, "anchored_elsewhere")
    assert underlag.anchoring_calls == [[{"id": i1, "document_id": doc_a, "journalEntryId": je1}]]

  async def test_reports_unknown_when_the_anchoring_read_could_not_classify_the_item(
    self, session: AsyncSession, company: UUID, user: User, underlag: Underlag
  ) -> None:
    tx1 = await tx(session, company, user)
    i1 = await item(session, company, user, matched_transaction_id=tx1, document_id=await doc(session, company, user))
    je1 = str(uuid4())
    underlag.booked = {tx1: je1}
    ctx, _, _ = make_ctx(session, company, user.id)
    data = body_of(await route("GET", "/items/:id")(self.req(i1), ctx))["data"]
    assert (data["matched_transaction_journal_entry_id"], data["underlag_status"]) == (je1, "unknown")

  async def test_skips_both_lookups_for_a_stamped_item_and_reports_null(self, session: AsyncSession, company: UUID, user: User, underlag: Underlag) -> None:
    tx1 = await tx(session, company, user)
    async with replica(session):
      i1 = await item(session, company, user, matched_transaction_id=tx1, created_journal_entry_id=uuid4())
    ctx, _, _ = make_ctx(session, company, user.id)
    data = body_of(await route("GET", "/items/:id")(self.req(i1), ctx))["data"]
    assert (data["matched_transaction_journal_entry_id"], data["underlag_status"]) == (None, None)
    assert underlag.booked_calls == [] and underlag.anchoring_calls == []

  async def test_reports_null_underlag_status_when_the_matched_transaction_is_not_booked(
    self, session: AsyncSession, company: UUID, user: User, underlag: Underlag
  ) -> None:
    i1 = await item(session, company, user, matched_transaction_id=await tx(session, company, user), document_id=await doc(session, company, user))
    ctx, _, _ = make_ctx(session, company, user.id)
    data = body_of(await route("GET", "/items/:id")(self.req(i1), ctx))["data"]
    assert (data["matched_transaction_journal_entry_id"], data["underlag_status"]) == (None, None)
    assert underlag.anchoring_calls == []


RECEIPT_READING = {
  "documentKind": "receipt",
  "supplier": {"name": "Kafé Exempel"},
  "invoice": {"invoiceDate": "2026-10-02", "currency": "SEK"},
  "totals": {"total": 148},
}


class TestGetItemReading:
  """GET /items/:id?include=reading"""

  async def seed(self, session: AsyncSession, company: UUID, user: User) -> str:
    doc_id = await stamped_doc(session, company, user, "claude-sonnet-4-6")
    await session.execute(
      text("UPDATE document_attachments SET mime_type = 'image/jpeg', extracted_data = CAST(:d AS jsonb) WHERE id = :id"),
      {"d": json.dumps(RECEIPT_READING), "id": doc_id},
    )
    return await item(session, company, user, document_id=doc_id, extracted_data=json.dumps(RECEIPT_READING))

  async def get(self, session: AsyncSession, company: UUID, user: User, item_id: str, **query: str) -> Any:
    ctx, _, _ = make_ctx(session, company, user.id)
    return await route("GET", "/items/:id")(make_request("GET", f"/items/{item_id}", query={"_id": item_id, **query}), ctx)

  async def test_leaves_the_reading_out_unless_asked(self, session: AsyncSession, company: UUID, user: User) -> None:
    assert "reading" not in body_of(await self.get(session, company, user, await self.seed(session, company, user)))["data"]

  async def test_adds_the_one_reading_each_field_with_its_source_and_evidence(self, session: AsyncSession, company: UUID, user: User) -> None:
    i1 = await self.seed(session, company, user)
    response = await self.get(session, company, user, i1, include="reading")
    assert response.status_code == 200
    reading = body_of(response)["data"]["reading"]
    assert reading["inbox_item_id"] == i1
    pick = lambda name: {k: reading["fields"][name][k] for k in ("value", "source", "evidence")}  # noqa: E731
    assert pick("seller_name") == {"value": "Kafé Exempel", "source": "vision", "evidence": "trolig"}
    assert pick("amount_due_for_payment") == {"value": 148, "source": "vision", "evidence": "trolig"}

  async def test_answers_500_when_the_reading_cannot_be_read(self, session: AsyncSession, company: UUID, user: User) -> None:
    i1 = await self.seed(session, company, user)
    await session.execute(text("ALTER TABLE document_extractions RENAME TO document_extractions_gone"))
    try:
      response = await self.get(session, company, user, i1, include="reading")
      assert (response.status_code, body_of(response)) == (500, {"error": "Kunde inte läsa underlagets fält"})
    finally:
      await session.execute(text("ALTER TABLE document_extractions_gone RENAME TO document_extractions"))


class TestGetItemBankMatch:
  """GET /items/:id bank_match"""

  READING = {
    "documentKind": "receipt",
    "supplier": {"name": "Clas Ohlson"},
    "invoice": {"invoiceDate": "2026-09-10", "currency": "SEK"},
    "totals": {"total": 499},
  }

  async def get(self, session: AsyncSession, company: UUID, user: User, item_id: str) -> dict[str, Any]:
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await route("GET", "/items/:id")(make_request("GET", f"/items/{item_id}", query={"_id": item_id}), ctx)
    assert response.status_code == 200
    return body_of(response)["data"]

  async def bank_row(self, session: AsyncSession, company: UUID, user: User) -> str:
    return await tx(session, company, user, amount=-499, tx_date=date(2026, 9, 12), merchant_name="CLAS OHLSON", description="Kortköp")

  async def test_null_for_an_item_with_no_proposal(self, session: AsyncSession, company: UUID, user: User) -> None:
    await self.bank_row(session, company, user)
    # Checked already, nothing found: an item never checked is looked up by the read itself (test_invoice_inbox_never_checked).
    checked = {"bank_match_checked_at": datetime(2026, 10, 1, tzinfo=UTC)}
    i1 = await item(session, company, user, document_id=await doc(session, company, user), extracted_data=json.dumps(self.READING), **checked)
    assert (await self.get(session, company, user, i1))["bank_match"] is None

  async def test_answers_the_proposal_re_checked_against_the_bank_row(self, session: AsyncSession, company: UUID, user: User) -> None:
    tx_id = await self.bank_row(session, company, user)
    i1 = await proposed(session, company, user, self.READING, tx_id, "rule_amount_date", "trolig")
    assert (await self.get(session, company, user, i1))["bank_match"] == {
      "transaction_id": tx_id,
      "date": "2026-09-12",
      "amount": -499,
      "currency": "SEK",
      "counterparty": "CLAS OHLSON",
      "basis": "rule_amount_date",
      "evidence_level": "trolig",
    }

  async def test_null_when_the_bank_row_was_booked_since_and_the_item_still_answers(self, session: AsyncSession, company: UUID, user: User) -> None:
    tx_id = await self.bank_row(session, company, user)
    i1 = await proposed(session, company, user, self.READING, tx_id, "rule_amount_date", "trolig")
    async with replica(session):
      await session.execute(text("UPDATE transactions SET journal_entry_id = gen_random_uuid() WHERE id = :id"), {"id": tx_id})
    assert (await self.get(session, company, user, i1))["bank_match"] is None


# ── match-transaction.test.ts ────────────────────────────────────────────────────────────────────────────────────


def match_req(path: str, item_id: str, body: Any = None) -> Any:
  return make_request("POST", path, body, query={"_id": item_id})


class TestMatchTransaction:
  async def test_returns_401_without_ctx(self) -> None:
    response = await route("POST", "/items/:id/match-transaction")(match_req("/items/i/match-transaction", "i"), None)
    assert response.status_code == 401

  async def test_returns_400_when_transaction_id_is_missing(self, session: AsyncSession, company: UUID, user: User) -> None:
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await route("POST", "/items/:id/match-transaction")(match_req("/items/i/match-transaction", str(uuid4()), {}), ctx)
    assert response.status_code == 400

  async def test_returns_404_when_transaction_is_outside_this_company(self, session: AsyncSession, company: UUID, user: User) -> None:
    other_user = await insert_user(session)
    other = await insert_company(session, other_user)
    foreign_tx = str(await insert_transaction(session, other, other_user))
    i1 = await item(session, company, user)
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await route("POST", "/items/:id/match-transaction")(match_req("/items/i/match-transaction", i1, {"transaction_id": foreign_tx}), ctx)
    assert response.status_code == 404

  async def test_sets_matched_transaction_id_and_mirrors_document_id_onto_the_transaction(self, session: AsyncSession, company: UUID, user: User) -> None:
    tx1, doc1 = await tx(session, company, user), await doc(session, company, user)
    i1 = await item(session, company, user, document_id=doc1)
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await route("POST", "/items/:id/match-transaction")(match_req("/items/i/match-transaction", i1, {"transaction_id": tx1}), ctx)
    assert response.status_code == 200
    assert body_of(response)["data"]["matched_transaction_id"] == tx1
    assert str((await fetch_row(session, "transactions", tx1))["document_id"]) == doc1

  async def test_does_not_overwrite_an_existing_tx_document_id(self, session: AsyncSession, company: UUID, user: User) -> None:
    existing = await doc(session, company, user)
    tx1 = await tx(session, company, user, document_id=existing)
    i1 = await item(session, company, user, document_id=await doc(session, company, user))
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await route("POST", "/items/:id/match-transaction")(match_req("/items/i/match-transaction", i1, {"transaction_id": tx1}), ctx)
    assert response.status_code == 200
    assert body_of(response)["data"]["matched_transaction_id"] == tx1
    assert str((await fetch_row(session, "transactions", tx1))["document_id"]) == existing


class TestMatchTransactionComparesBothSides:
  """crm#1479: a file dropped on the wrong purchase in the Inkorg became underlag on that purchase's verifikat. The drop
  asks for the comparison (check_fit); the person's "attach anyway" sends mismatch_reason."""

  MISMATCH = {
    "document_vendor": "Synthetic AI Ltd",
    "document_amount": 90,
    "document_currency": "EUR",
    "document_amount_sek": 1029.6,
    "transaction_text": "PODCASTTOOL",
    "transaction_amount": -202.78,
    "transaction_currency": "SEK",
  }

  @pytest.fixture
  def fit(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    fit: dict[str, Any] = {"gates": [], "checks": [], "refusal": None}

    def gate(_session: Any, company_id: Any, mismatch_reason: object) -> Any:
      fit["gates"].append((company_id, mismatch_reason))

      async def check(document_id: str, row: Any) -> Any:
        fit["checks"].append((document_id, str(row["id"])))
        return fit["refusal"]

      return check

    monkeypatch.setattr(inbox_item_routes, "document_fit_gate", gate)
    return fit

  async def match(self, session: AsyncSession, company: UUID, user: User, item_id: str, body: dict[str, Any]) -> Any:
    ctx, _, _ = make_ctx(session, company, user.id)
    return await route("POST", "/items/:id/match-transaction")(match_req("/items/i/match-transaction", item_id, body), ctx)

  async def test_refuses_with_409_doc_row_mismatch_naming_both_sides_and_writes_nothing(
    self, session: AsyncSession, company: UUID, user: User, fit: dict[str, Any]
  ) -> None:
    fit["refusal"] = {
      "code": "DOC_ROW_MISMATCH",
      "details": self.MISMATCH,
      "messageSv": "Underlaget verkar höra till ett annat köp: det är från Synthetic AI Ltd på 90,00 €",
    }
    tx1, doc1 = await tx(session, company, user, amount=Decimal("-202.78"), description="PODCASTTOOL"), await doc(session, company, user)
    i1 = await item(session, company, user, document_id=doc1)
    response = await self.match(session, company, user, i1, {"transaction_id": tx1, "check_fit": True})
    error = body_of(response)["error"]
    assert (response.status_code, error["code"], error["details"]) == (409, "DOC_ROW_MISMATCH", self.MISMATCH)
    assert "Synthetic AI Ltd" in error["message"]
    assert (fit["gates"], fit["checks"]) == ([(str(company), None)], [(doc1, tx1)])
    assert (await fetch_row(session, "transactions", tx1))["document_id"] is None
    assert (await fetch_row(session, "invoice_inbox_items", i1))["matched_transaction_id"] is None

  async def test_links_it_when_the_person_confirms(self, session: AsyncSession, company: UUID, user: User, fit: dict[str, Any]) -> None:
    tx1 = await tx(session, company, user)
    i1 = await item(session, company, user, document_id=await doc(session, company, user))
    body = {"transaction_id": tx1, "check_fit": True, "mismatch_reason": "confirmed_in_app"}
    assert (await self.match(session, company, user, i1, body)).status_code == 200
    assert fit["gates"] == [(str(company), "confirmed_in_app")]
    assert str((await fetch_row(session, "invoice_inbox_items", i1))["matched_transaction_id"]) == tx1

  async def test_does_not_compare_for_the_pickers_that_show_both_sides(self, session: AsyncSession, company: UUID, user: User, fit: dict[str, Any]) -> None:
    tx1 = await tx(session, company, user, document_id=await doc(session, company, user))
    i1 = await item(session, company, user, document_id=await doc(session, company, user))
    assert (await self.match(session, company, user, i1, {"transaction_id": tx1})).status_code == 200
    assert fit["gates"] == []


class TestUnmatchTransaction:
  async def test_clears_matched_transaction_id_and_mirrors_the_unmatch_onto_the_transaction(self, session: AsyncSession, company: UUID, user: User) -> None:
    doc1 = await doc(session, company, user)
    tx1 = await tx(session, company, user, document_id=doc1)
    i1 = await item(session, company, user, document_id=doc1, matched_transaction_id=tx1)
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await route("POST", "/items/:id/unmatch-transaction")(match_req("/items/i/unmatch-transaction", i1), ctx)
    assert response.status_code == 200
    assert body_of(response)["data"] == {"id": i1, "matched_transaction_id": None}
    assert (await fetch_row(session, "transactions", tx1))["document_id"] is None

  async def test_returns_401_without_ctx(self) -> None:
    assert (await route("POST", "/items/:id/unmatch-transaction")(match_req("/items/i/unmatch-transaction", "i"), None)).status_code == 401


# ── fields-patch-merge.test.ts ───────────────────────────────────────────────────────────────────────────────────


def full_extraction() -> dict[str, Any]:
  """A row the extractor filled in completely, classification and all."""
  return {
    "documentKind": "receipt",
    "merchantCategory": "restaurant",
    "legibility": "good",
    "purchaseTime": "2026-07-14T19:12:00Z",
    "payment": {"method": "card", "cardLast4": "3667"},
    "suggestedTemplateId": "tmpl-representation",
    "pages": {"total": 1, "analyzed": 1},
    "supplier": {"name": "Restaurang Exempel AB", "orgNumber": "556812-9930", "vatNumber": None, "address": None, "bankgiro": None, "plusgiro": None},
    "invoice": {"invoiceNumber": "8841", "invoiceDate": "2026-07-14", "dueDate": None, "paymentReference": None, "currency": "SEK"},
    "lineItems": [{"description": "Restaurangnota", "quantity": 1, "unitPrice": 2264.15, "lineTotal": 2264.15, "vatRate": 6, "accountSuggestion": None}],
    "totals": {"subtotal": 2264.15, "vatAmount": 135.85, "total": 2400},
    "vatBreakdown": [{"rate": 6, "base": 2264.15, "amount": 135.85}],
    "confidence": 0.91,
  }


class TestPatchFields:
  async def edit(self, session: AsyncSession, company: UUID, user: User, body: Any, extracted: dict[str, Any] | None = None, **columns: Any) -> tuple[Any, str]:
    import json

    i1 = await item(session, company, user, **columns)
    await session.execute(
      text("UPDATE invoice_inbox_items SET extracted_data = CAST(:d AS jsonb) WHERE id = :id"), {"d": json.dumps(extracted or full_extraction()), "id": i1}
    )
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await route("PATCH", "/items/:id/fields")(make_request("PATCH", f"/items/{i1}/fields", body, query={"_id": i1}), ctx)
    return response, i1

  async def merged(self, session: AsyncSession, item_id: str) -> dict[str, Any]:
    return (await fetch_row(session, "invoice_inbox_items", item_id))["extracted_data"]

  async def test_keeps_every_field_the_edit_did_not_mention(self, session: AsyncSession, company: UUID, user: User) -> None:
    response, i1 = await self.edit(session, company, user, {"supplier": {"name": "Restaurang Exempel"}})
    assert response.status_code == 200
    merged = await self.merged(session, i1)
    assert merged["documentKind"] == "receipt"
    assert merged["suggestedTemplateId"] == "tmpl-representation"
    assert merged["merchantCategory"] == "restaurant"
    assert merged["legibility"] == "good"
    assert merged["purchaseTime"] == "2026-07-14T19:12:00Z"
    assert merged["payment"] == {"method": "card", "cardLast4": "3667"}

  async def test_loses_nothing_that_was_on_the_row_before_the_edit(self, session: AsyncSession, company: UUID, user: User) -> None:
    _, i1 = await self.edit(session, company, user, {"totals": {"total": 2500}})
    merged = await self.merged(session, i1)
    for key in full_extraction():
      assert key in merged, f"`{key}` was dropped by the merge"

  async def test_still_applies_the_edit_it_was_given(self, session: AsyncSession, company: UUID, user: User) -> None:
    _, i1 = await self.edit(session, company, user, {"totals": {"total": 2500}})
    merged = await self.merged(session, i1)
    assert merged["totals"]["total"] == 2500
    assert merged["totals"]["vatAmount"] == 135.85
    assert merged["supplier"]["name"] == "Restaurang Exempel AB"

  async def test_clears_total_source_when_the_user_edits_totalt(self, session: AsyncSession, company: UUID, user: User) -> None:
    _, i1 = await self.edit(session, company, user, {"totals": {"total": 2500}}, {**full_extraction(), "totalSource": "prominent"})
    merged = await self.merged(session, i1)
    assert merged["totals"]["total"] == 2500
    assert merged["totalSource"] is None

  async def test_keeps_total_source_when_the_edit_touches_another_field(self, session: AsyncSession, company: UUID, user: User) -> None:
    _, i1 = await self.edit(session, company, user, {"supplier": {"name": "SEB"}}, {**full_extraction(), "totalSource": "prominent"})
    assert (await self.merged(session, i1))["totalSource"] == "prominent"

  async def test_lets_a_person_say_what_the_document_is_and_name_the_invoice_a_credit_note_credits(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    response, i1 = await self.edit(
      session,
      company,
      user,
      {"documentKind": "supplier_invoice", "invoice": {"creditedInvoiceNumber": "10234"}},
      {**full_extraction(), "documentKind": "credit_note"},
    )
    assert response.status_code == 200
    merged = await self.merged(session, i1)
    assert merged["documentKind"] == "supplier_invoice"
    assert merged["invoice"]["creditedInvoiceNumber"] == "10234"
    assert merged["invoice"]["invoiceNumber"] == "8841"

  async def test_refuses_a_document_kind_outside_the_vocabulary(self, session: AsyncSession, company: UUID, user: User) -> None:
    response, _ = await self.edit(session, company, user, {"documentKind": "parking_ticket"})
    assert response.status_code == 400

  async def test_returns_409_when_the_row_changed_under_the_edit(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.documents import inbox_item_actions

    real_fetch = inbox_item_actions.repository.fetch
    raced = False

    async def racing_fetch(s: AsyncSession, sql: str, params: Any = None) -> Any:
      nonlocal raced
      out = await real_fetch(s, sql, params)
      # A racing autosave lands between the read and the conditional write.
      if not raced and sql.lstrip().startswith("SELECT id, document_id, extracted_data, created_supplier_invoice_id, updated_at"):
        raced = True
        async with replica(s):
          await s.execute(
            text("UPDATE invoice_inbox_items SET updated_at = updated_at + interval '1 second' WHERE id = CAST(:id AS uuid)"), {"id": params["id"]}
          )
      return out

    monkeypatch.setattr(inbox_item_actions.repository, "fetch", racing_fetch)
    response, _ = await self.edit(session, company, user, {"totals": {"total": 2500}})
    assert response.status_code == 409
    error = body_of(response)["error"]
    assert error["code"] == "INBOX_ITEM_EDIT_CONFLICT"
    assert "samtidigt" in error["message"]

  async def test_refuses_once_the_item_became_a_supplier_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    async with replica(session):
      response, _ = await self.edit(session, company, user, {"totals": {"total": 2500}}, created_supplier_invoice_id=uuid4())
    assert response.status_code == 409
    error = body_of(response)["error"]
    assert error["code"] == "INBOX_ITEM_EDIT_LOCKED"
    assert "leverantörsfaktura" in error["message"]


# ── purchases-route.test.ts ──────────────────────────────────────────────────────────────────────────────────────


def purchase(**over: Any) -> dict[str, Any]:
  return {
    "id": "tx-1",
    "company_id": "company-1",
    "date": "2026-07-23",
    "description": "OPENAI  CHATGPT SUBSCR",
    "merchant_name": None,
    "amount": Decimal(-229),
    "currency": "SEK",
    "amount_sek": None,
    "exchange_rate": None,
    "journal_entry_id": None,
    **over,
  }


class Purchases:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.result: list[dict[str, Any]] | Exception = []
    self.calls: list[Any] = []

    async def fetch(_session: Any, company_id: Any, **_kw: Any) -> list[dict[str, Any]]:
      self.calls.append(company_id)
      if isinstance(self.result, Exception):
        raise self.result
      return self.result

    monkeypatch.setattr(inbox_item_routes, "fetch_purchases_without_underlag", fetch)


@pytest.fixture
def purchases(monkeypatch: pytest.MonkeyPatch) -> Purchases:
  return Purchases(monkeypatch)


class TestPurchases:
  async def get(self, session: AsyncSession, company: UUID, user: User) -> Any:
    ctx, _, _ = make_ctx(session, company, user.id)
    return await route("GET", "/purchases")(make_request("GET", "/purchases"), ctx)

  async def test_returns_401_without_a_context(self) -> None:
    assert (await route("GET", "/purchases")(make_request("GET", "/purchases"), None)).status_code == 401

  async def test_returns_the_purchases_with_a_count(self, session: AsyncSession, company: UUID, user: User, purchases: Purchases) -> None:
    purchases.result = [purchase(), purchase(id="tx-2")]
    data = body_of(await self.get(session, company, user))["data"]
    assert data["count"] == 2
    assert len(data["purchases"]) == 2

  async def test_says_where_the_invoice_lives_when_the_supplier_keeps_it_behind_a_login(
    self, session: AsyncSession, company: UUID, user: User, purchases: Purchases
  ) -> None:
    purchases.result = [purchase()]
    portal = body_of(await self.get(session, company, user))["data"]["purchases"][0]["portal"]
    assert portal["vendor"] == "OpenAI"
    assert "https://" in portal["url"]

  async def test_offers_no_portal_for_a_payment_that_has_no_invoice(self, session: AsyncSession, company: UUID, user: User, purchases: Purchases) -> None:
    purchases.result = [purchase(description="Lön Juli Jakob Överföring via internet", merchant_name=None)]
    assert body_of(await self.get(session, company, user))["data"]["purchases"][0]["portal"] is None

  async def test_offers_no_portal_for_a_supplier_the_directory_does_not_know(
    self, session: AsyncSession, company: UUID, user: User, purchases: Purchases
  ) -> None:
    purchases.result = [purchase(description="ALVIKS KOETT OCH FISK K3667", merchant_name="Alviks Kött och Fisk")]
    assert body_of(await self.get(session, company, user))["data"]["purchases"][0]["portal"] is None

  async def test_carries_the_vendors_stored_icon_when_there_is_one_read_from_the_banks_merchant_and_text(
    self, session: AsyncSession, company: UUID, user: User, purchases: Purchases, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    icon = "https://db.example/storage/v1/object/public/logos/vendor-icons/abc.png"
    asked: list[dict[str, Any]] = []

    async def urls(refs: list[dict[str, Any]], **_: Any) -> dict[str, str]:
      asked.extend(refs)
      return {"tx-1": icon}

    monkeypatch.setattr(inbox_item_routes.vendor_logos, "vendor_logo_urls", urls)
    purchases.result = [purchase(merchant_name="Loopia AB", description="LOOPIA AB"), purchase(id="tx-2")]
    data = body_of(await self.get(session, company, user))["data"]
    assert asked == [
      {"key": "tx-1", "name": "Loopia AB", "texts": ["LOOPIA AB"]},
      {"key": "tx-2", "name": "OPENAI  CHATGPT SUBSCR", "texts": ["OPENAI  CHATGPT SUBSCR"]},
    ]
    assert [p["logo_url"] for p in data["purchases"]] == [icon, None]

  async def test_answers_the_company_its_own_portal_for_every_purchase_from_that_supplier_before_the_directory(
    self, session: AsyncSession, company: UUID, user: User, purchases: Purchases
  ) -> None:
    ids = {}
    for key, vendor, url in (
      ("telia sverige", "Telia", "https://minasidor.telia.se/foretag"),
      ("openai chatgpt subscr", "OpenAI", "https://openai.example.se/billing"),
    ):
      ids[vendor] = str(
        (
          await session.execute(
            text("INSERT INTO company_portals (company_id, counterparty_key, vendor_name, url) VALUES (:c, :k, :v, :u) RETURNING id"),
            {"c": company, "k": key, "v": vendor, "u": url},
          )
        ).scalar_one()
      )
    purchases.result = [
      purchase(id="tx-oct", description="TELIA SVERIGE AB"),
      purchase(id="tx-sep", description="TELIA SVERIGE AB AUTOGIRO"),
      purchase(id="tx-ai"),
      purchase(id="tx-hetz", description="HETZNER ONLINE GMBH K3667"),
    ]
    telia = {"vendor": "Telia", "url": "https://minasidor.telia.se/foretag", "note": None, "id": ids["Telia"]}
    assert [p["portal"] for p in body_of(await self.get(session, company, user))["data"]["purchases"]] == [
      telia,
      telia,
      {"vendor": "OpenAI", "url": "https://openai.example.se/billing", "note": None, "id": ids["OpenAI"]},
      {"vendor": "Hetzner", "url": "https://accounts.hetzner.com/invoice", "note": None, "id": None},
    ]

  async def test_scopes_the_lookup_to_the_callers_company(self, session: AsyncSession, company: UUID, user: User, purchases: Purchases) -> None:
    await self.get(session, company, user)
    assert purchases.calls == [str(company)]

  async def test_reports_a_failure_as_a_failure(self, session: AsyncSession, company: UUID, user: User, purchases: Purchases) -> None:
    purchases.result = RuntimeError("boom")
    assert (await self.get(session, company, user)).status_code == 500


# ── inbound-history-route.test.ts ────────────────────────────────────────────────────────────────────────────────

EMAIL_ID = "6ec3164f-1f59-40e7-acd2-ebedf9c4d56e"


def event_payload(inbox_id: str) -> dict[str, Any]:
  return {
    "inbox_id": inbox_id,
    "custom_domain": False,
    "tags": ["ver"],
    "unknown_tag_count": 0,
    "kind_hint": "receipt",
    "tag_conflict": False,
    "outcome": "attachments",
    "attachment_count": 2,
    "inbox_item_id": None,
    "attachments": [
      {"id": "att-1", "outcome": "filed", "inbox_item_id": "item-1"},
      {"id": "att-2", "outcome": "failed", "inbox_item_id": "item-2"},
    ],
  }


async def insert_event(session: AsyncSession, company: UUID, payload: dict[str, Any], occurred_at: datetime, *, event_type: str = "InboundMailReceived") -> str:
  import json

  event_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO processing_history (event_id, company_id, correlation_id, aggregate_type, aggregate_id, event_type, payload, actor, occurred_at)
      VALUES (:e, :c, :corr, 'System', :corr, :t, CAST(:p AS jsonb), CAST(:a AS jsonb), :at)
    """),
    {
      "e": event_id,
      "c": company,
      "corr": EMAIL_ID,
      "t": event_type,
      "p": json.dumps(payload),
      "a": '{"type": "system", "id": "resend-inbound"}',
      "at": occurred_at,
    },
  )
  return str(event_id)


async def insert_inbox(session: AsyncSession, company: UUID, local_part: str = "acme-ab-x7f2") -> str:
  """The company's active inbox (provisioned with the company), under a known address."""
  return str(
    (
      await session.execute(
        text("UPDATE company_inboxes SET local_part = :l WHERE company_id = :c AND status = 'active' RETURNING id"), {"c": company, "l": local_part}
      )
    ).scalar_one()
  )


class TestInboundHistory:
  async def get(self, session: AsyncSession, company: UUID, user: User, query: dict[str, str] | None = None) -> Any:
    ctx, _, _ = make_ctx(session, company, user.id)
    return await route("GET", "/inbound-history")(make_request("GET", "/inbound-history", query=query), ctx)

  @pytest.mark.parametrize("days", ["0", "-1", "366", "abc", "1.5"])
  async def test_returns_400_for_days(self, session: AsyncSession, company: UUID, user: User, days: str) -> None:
    assert (await self.get(session, company, user, {"days": days})).status_code == 400

  async def test_returns_the_company_scoped_inbound_mail_received_events_newest_first_30_days_by_default(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    inbox_id = await insert_inbox(session, company)
    now = datetime.now(UTC)
    newest = await insert_event(session, company, event_payload(inbox_id), now - timedelta(days=1))
    older = await insert_event(session, company, event_payload(inbox_id), now - timedelta(days=2))
    await insert_event(session, company, event_payload(inbox_id), now - timedelta(days=31))  # outside the window
    await insert_event(session, company, event_payload(inbox_id), now, event_type="DocumentIngested")  # another event type
    other_user = await insert_user(session)
    other = await insert_company(session, other_user)
    await insert_event(session, other, event_payload(inbox_id), now)  # another company

    response = await self.get(session, company, user)
    assert response.status_code == 200
    data = body_of(response)["data"]
    assert (data["days"], data["has_more"]) == (30, False)
    assert [m["event_id"] for m in data["mails"]] == [newest, older]
    first = data["mails"][0]
    assert {k: v for k, v in first.items() if k != "occurred_at"} == {
      "event_id": newest,
      "email_id": EMAIL_ID,
      **event_payload(inbox_id),
      # Resolved at read time for the company's own members; the event itself carries no address.
      "inbox_local_part": "acme-ab-x7f2",
      "inbox_status": "active",
    }
    assert list(first)[:3] == ["event_id", "email_id", "occurred_at"]

  async def test_marks_a_mail_whose_inbox_row_is_gone_with_no_address(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_event(session, company, event_payload(str(uuid4())), datetime.now(UTC))
    assert body_of(await self.get(session, company, user))["data"]["mails"][0]["inbox_local_part"] is None

  async def test_honours_an_explicit_window(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_event(session, company, event_payload(str(uuid4())), datetime.now(UTC) - timedelta(days=8))
    assert body_of(await self.get(session, company, user, {"days": "7"}))["data"] == {"days": 7, "has_more": False, "mails": []}

  async def test_caps_the_list_at_200_and_says_when_older_mail_in_the_window_was_cut_off(self, session: AsyncSession, company: UUID, user: User) -> None:
    inbox_id = await insert_inbox(session, company)
    now = datetime.now(UTC)
    for i in range(201):
      await insert_event(session, company, event_payload(inbox_id), now - timedelta(minutes=i))
    data = body_of(await self.get(session, company, user))["data"]
    assert data["has_more"] is True
    assert len(data["mails"]) == 200

  async def test_returns_500_when_the_read_fails(self, session: AsyncSession, company: UUID, user: User) -> None:
    await session.execute(text("ALTER TABLE processing_history RENAME COLUMN payload TO payload_gone"))
    try:
      assert (await self.get(session, company, user)).status_code == 500
    finally:
      await session.execute(text("ALTER TABLE processing_history RENAME COLUMN payload_gone TO payload"))
