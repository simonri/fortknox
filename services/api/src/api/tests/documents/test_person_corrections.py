"""Port of src/lib/documents/__tests__/person-corrections.test.ts. keep_stored_person_choices reads the migrated
database instead of the TS's queued read; its failures are injected at repository.fetch. The purchase category is
carried by purchasing's keep_person_purchase_category (a behaving stub until purchasing.api.07)."""

import json
from typing import Any

import pytest
from api.documents import repository
from api.documents.inbox_item_actions import merge_inbox_item_fields
from api.documents.person_corrections import (
  carried_person_fields,
  correction_paths,
  keep_person_choices,
  keep_person_corrections,
  keep_stored_person_choices,
  person_field_paths,
  with_person_fields,
)
from api.documents.repository import Fetched
from api.tests.documents.conftest import seed
from api.tests.fixtures.pg import Seeded
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

CHOICE = {"code": "expense.equipment.hardware", "source": "person", "set_at": "2026-10-15T09:00:00.000Z", "set_via": "dashboard"}

MODEL: dict[str, Any] = {
  "supplier": {"name": "Exempel AB", "orgNumber": "5500000001", "vatNumber": None, "address": None, "bankgiro": "1234567", "plusgiro": None},
  "invoice": {"invoiceNumber": "F-1", "invoiceDate": "2026-10-01", "dueDate": "2026-10-31", "paymentReference": None, "currency": "SEK"},
  "lineItems": [],
  "totals": {"subtotal": 100, "vatAmount": 25, "total": 125},
  "vatBreakdown": [],
  "totalSource": "prominent",
  "confidence": 1,
}

FRESH: dict[str, Any] = {
  **MODEL,
  "supplier": {**MODEL["supplier"], "name": "Exempel Aktiebolag"},
  "invoice": {**MODEL["invoice"], "dueDate": "2026-11-15"},
  "totals": {"subtotal": 100, "vatAmount": 25, "total": 130},
}


class TestCorrectionPaths:
  def test_names_every_key_a_correction_writes_a_cleared_field_included_in_one_order(self) -> None:
    """The TS's `invoice: { dueDate: undefined }` is a key the parse output does not carry."""
    assert correction_paths({"totals": {"total": 99}, "supplier": {"name": "Ny", "bankgiro": None}, "invoice": {}, "documentKind": "receipt"}) == [
      "documentKind",
      "supplier.name",
      "supplier.bankgiro",
      "totals.total",
    ]
    assert correction_paths({}) == []


class TestPersonFieldPathsAndWithPersonFields:
  def test_reads_only_known_paths_and_merges_new_ones_without_duplicates(self) -> None:
    assert person_field_paths({"personFields": ["totals.total", "nope", 7, "supplier.name"]}) == ["supplier.name", "totals.total"]
    assert person_field_paths(None) == []
    assert person_field_paths({"personFields": "supplier.name"}) == []
    assert with_person_fields({"personFields": ["totals.total"]}, ["supplier.name", "totals.total"]) == {"personFields": ["supplier.name", "totals.total"]}

  def test_leaves_a_reading_without_new_paths_untouched(self) -> None:
    reading = {"supplier": {"name": "x"}}
    assert with_person_fields(reading, []) is reading


class TestMergeInboxItemFields:
  def test_records_the_paths_a_correction_wrote_beside_the_reading(self) -> None:
    merged = merge_inbox_item_fields(MODEL, {"invoice": {"dueDate": "2026-12-01"}})
    assert merged["personFields"] == ["invoice.dueDate"]
    again = merge_inbox_item_fields(merged, {"supplier": {"name": None}})
    assert again["personFields"] == ["supplier.name", "invoice.dueDate"]


class TestKeepPersonCorrections:
  def test_copies_what_a_person_corrected_onto_a_new_reading_and_keeps_the_list(self) -> None:
    corrected = merge_inbox_item_fields(MODEL, {"invoice": {"dueDate": "2026-12-01"}, "supplier": {"name": None}})
    out = keep_person_corrections(corrected, FRESH)
    assert out["invoice"] == {**FRESH["invoice"], "dueDate": "2026-12-01"}
    assert out["supplier"] == {**FRESH["supplier"], "name": None}
    assert out["totals"] == FRESH["totals"]
    assert out["personFields"] == ["supplier.name", "invoice.dueDate"]

  def test_keeps_a_hand_set_total_verified(self) -> None:
    corrected = merge_inbox_item_fields(MODEL, {"totals": {"total": 125.5}})
    out = keep_person_corrections(corrected, FRESH)
    assert out["totals"]["total"] == 125.5
    assert out["totalSource"] is None

  def test_carries_the_kind_a_person_set(self) -> None:
    corrected = merge_inbox_item_fields(MODEL, {"documentKind": "credit_note"})
    assert keep_person_corrections(corrected, FRESH)["documentKind"] == "credit_note"

  def test_returns_the_new_reading_as_it_is_when_nothing_was_corrected(self) -> None:
    assert keep_person_corrections(MODEL, FRESH) is FRESH
    assert keep_person_corrections(None, FRESH) is FRESH
    assert carried_person_fields(MODEL) is False


class TestKeepPersonChoices:
  def test_carries_the_corrected_fields_and_the_purchase_category_together(self) -> None:
    corrected = {**merge_inbox_item_fields(MODEL, {"invoice": {"invoiceNumber": "F-9"}}), "purchaseCategory": CHOICE}
    out = keep_person_choices(corrected, FRESH)
    assert out["invoice"]["invoiceNumber"] == "F-9"
    assert out["purchaseCategory"] == CHOICE
    assert carried_person_fields(corrected) is True


async def _item(session: AsyncSession, s: Seeded, extracted: dict[str, Any]) -> str:

  item = (
    await session.execute(
      text(
        "INSERT INTO invoice_inbox_items (company_id, user_id, status, source, extracted_data)"
        + " VALUES (:c, :u, 'received', 'upload', CAST(:e AS jsonb)) RETURNING id"
      ),
      {"c": s.company_id, "u": s.user_id, "e": json.dumps(extracted)},
    )
  ).scalar_one()
  return str(item)


@pytest.mark.asyncio
class TestKeepStoredPersonChoices:
  async def test_reads_the_row_scoped_to_the_company_and_carries_what_the_person_decided(self, session: AsyncSession) -> None:
    s = await seed(session)
    corrected = {**merge_inbox_item_fields(MODEL, {"invoice": {"invoiceNumber": "F-9"}}), "purchaseCategory": CHOICE}
    item = await _item(session, s, corrected)
    reading, carried_fields = await keep_stored_person_choices(session, item, s.company_id, FRESH)
    assert carried_fields is True
    assert reading["invoice"]["invoiceNumber"] == "F-9"
    assert reading["purchaseCategory"] == CHOICE
    other = await seed(session)
    assert await keep_stored_person_choices(session, item, other.company_id, FRESH) == (FRESH, False)

  async def test_carries_nothing_when_the_read_fails_so_the_extraction_still_lands(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed(session)
    item = await _item(session, s, {**merge_inbox_item_fields(MODEL, {"invoice": {"invoiceNumber": "F-9"}})})

    async def failed(*_args: Any, **_kwargs: Any) -> Fetched:
      return Fetched(rows=[], error={"message": "timeout"})

    monkeypatch.setattr(repository, "fetch", failed)
    assert await keep_stored_person_choices(session, item, s.company_id, FRESH) == (FRESH, False)

    async def broken(*_args: Any, **_kwargs: Any) -> Fetched:
      raise RuntimeError("no client")

    monkeypatch.setattr(repository, "fetch", broken)
    assert await keep_stored_person_choices(session, item, s.company_id, FRESH) == (FRESH, False)
