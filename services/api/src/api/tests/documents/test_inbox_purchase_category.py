"""Port of src/lib/documents/__tests__/inbox-purchase-category.test.ts. The writes run against the migrated database
instead of the TS's queued reads; a failed statement is injected at repository.fetch. What the item reads after the
write (Ditt val, or the proposal once cleared) comes from purchasing's resolve_inbox_purchase_categories, a stub that
answers null until purchasing.api.07: those answers are separate needs_stub cases, the writes run now."""

import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.logger import create_logger
from api.common.zod import safe_parse
from api.documents import repository
from api.documents.inbox_convert import OperationContext
from api.documents.inbox_purchase_category import SetInboxPurchaseCategorySchema, reading_label, set_inbox_item_purchase_category, with_purchase_category
from api.documents.repository import Fetched
from api.tests.documents.conftest import insert_doc, row, seed
from api.tests.fixtures.pg import Seeded
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 10, 15, 9, 30, tzinfo=UTC)
NOW_ISO = "2026-10-15T09:30:00.000Z"

READING: dict[str, Any] = {
  "documentKind": "receipt",
  "merchantCategory": "other",
  "supplier": {"name": "Clas Ohlson AB"},
  "invoice": {"currency": "SEK"},
  "lineItems": [{"description": "Okänd vara", "lineTotal": 100}],
  "totals": {"total": 125},
}

RESOLVER_STUB = pytest.mark.needs_stub("api.supplier_invoices.inbox_purchase_category.resolve_inbox_purchase_categories (purchasing.api.07)")


class TestWithPurchaseCategory:
  def test_sets_the_choice_beside_everything_else_on_the_reading(self) -> None:
    assert with_purchase_category(READING, "expense.equipment.tools", NOW_ISO, "dashboard") == {
      **READING,
      "purchaseCategory": {"code": "expense.equipment.tools", "source": "person", "set_at": NOW_ISO, "set_via": "dashboard"},
    }

  def test_removes_the_key_for_null_and_only_the_key(self) -> None:
    with_choice = {**READING, "purchaseCategory": {"code": "expense.equipment.hardware", "source": "person"}}
    assert with_purchase_category(with_choice, None, NOW_ISO, "api") == READING


class TestReadingLabel:
  def test_trims_as_string_prototype_trim_does(self) -> None:
    # JS trim() strips U+FEFF and keeps the U+001C..U+001F separators, unlike str.strip().
    label = reading_label({"supplier": {"name": "\ufeffClas Ohlson AB\ufeff"}, "invoice": {"invoiceNumber": "\x1cF-1042\x1f"}})
    assert label == {"supplier_name": "Clas Ohlson AB", "invoice_number": "\x1cF-1042\x1f"}

  def test_a_reading_without_the_fields_names_nothing(self) -> None:
    assert reading_label({}) == {}


class TestSetInboxPurchaseCategorySchema:
  def test_takes_a_taxonomy_code_or_null_nothing_else(self) -> None:
    assert safe_parse(SetInboxPurchaseCategorySchema, {"code": "expense.software.saas"}).success
    assert safe_parse(SetInboxPurchaseCategorySchema, {"code": None}).success
    assert not safe_parse(SetInboxPurchaseCategorySchema, {"code": "software"}).success
    assert not safe_parse(SetInboxPurchaseCategorySchema, {}).success

  def test_takes_every_time_as_an_optional_boolean_so_old_callers_are_unchanged(self) -> None:
    assert safe_parse(SetInboxPurchaseCategorySchema, {"code": "expense.software.saas", "every_time": True}).success
    assert safe_parse(SetInboxPurchaseCategorySchema, {"code": None, "every_time": False}).success
    assert not safe_parse(SetInboxPurchaseCategorySchema, {"code": "expense.software.saas", "every_time": "yes"}).success


class Spy:
  """Records the statements repository.fetch runs; `fail` answers the first statement with that prefix with an error,
  `before` runs a statement of the test's own ahead of the first statement with its prefix."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession, *, fail: str | None = None, before: tuple[str, str] | None = None) -> None:
    self.statements: list[str] = []
    real = repository.fetch

    async def spy(session_: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> Fetched:
      statement = " ".join(sql.split())
      self.statements.append(statement)
      nonlocal fail, before
      if fail is not None and statement.startswith(fail):
        fail = None
        return Fetched(rows=[], error={"message": "boom"})
      if before is not None and statement.startswith(before[0]):
        await session.execute(text(before[1]))
        before = None
      return await real(session_, sql, params)

    monkeypatch.setattr(repository, "fetch", spy)

  def writes(self) -> list[str]:
    return [s.split(" SET ")[0].removeprefix("UPDATE ") for s in self.statements if s.startswith("UPDATE")]


def _ctx(session: AsyncSession, s: Seeded) -> OperationContext:
  return OperationContext(session=session, company_id=s.company_id, user_id=s.user_id, log=create_logger("inbox-purchase-category-test"))


async def _supplier(session: AsyncSession, s: Seeded, name: str = "Clas Ohlson") -> UUID:
  supplier_id = uuid4()
  await session.execute(
    text("INSERT INTO suppliers (id, user_id, company_id, name, default_purchase_category) VALUES (:id, :u, :c, :n, 'expense.equipment.hardware')"),
    {"id": supplier_id, "u": s.user_id, "c": s.company_id, "n": name},
  )
  return supplier_id


async def _item(session: AsyncSession, s: Seeded, extracted: dict[str, Any] | None = READING, **columns: Any) -> UUID:
  values = {"company_id": s.company_id, "user_id": s.user_id, "status": "received", "source": "upload", **columns}
  binds = ", ".join(f":{k}" for k in values)
  return (
    await session.execute(
      text(f"INSERT INTO invoice_inbox_items ({', '.join(values)}, extracted_data) VALUES ({binds}, CAST(:e AS jsonb)) RETURNING id"),
      {**values, "e": json.dumps(extracted) if extracted is not None else None},
    )
  ).scalar_one()


async def _reading(session: AsyncSession, item: UUID) -> Any:
  found = await row(session, "SELECT extracted_data FROM invoice_inbox_items WHERE id = :id", id=item)
  assert found is not None
  return found["extracted_data"]


async def _instruction(session: AsyncSession, supplier: UUID) -> Any:
  found = await row(session, "SELECT default_purchase_category FROM suppliers WHERE id = :id", id=supplier)
  assert found is not None
  return found["default_purchase_category"]


async def _supplier_invoice(session: AsyncSession, s: Seeded, supplier: UUID) -> UUID:
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, total, remaining_amount)
      VALUES (:id, :u, :c, :sup, 1, 'SI-1', '2026-06-01', '2026-06-30', 1000, 1000)
    """),
    {"id": invoice_id, "u": s.user_id, "c": s.company_id, "sup": supplier},
  )
  return invoice_id


@pytest.mark.asyncio
class TestSetInboxItemPurchaseCategory:
  async def test_404_for_an_id_that_is_no_uuid_without_reading(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed(session)
    spy = Spy(monkeypatch, session)
    out = await set_inbox_item_purchase_category(_ctx(session, s), "item-1", "expense.equipment.hardware", via="dashboard")
    assert out == {"ok": False, "code": "INBOX_ITEM_NOT_FOUND"}
    assert spy.statements == []

  async def test_404_for_an_item_outside_the_company(self, session: AsyncSession) -> None:
    s = await seed(session)
    other = await seed(session)
    item = await _item(session, other)
    out = await set_inbox_item_purchase_category(_ctx(session, s), str(item), "expense.equipment.hardware", via="dashboard")
    assert out == {"ok": False, "code": "INBOX_ITEM_NOT_FOUND"}
    assert await _reading(session, item) == READING

  async def test_409_inbox_item_edit_locked_once_converted_writing_nothing(self, session: AsyncSession) -> None:
    s = await seed(session)
    invoice = await _supplier_invoice(session, s, await _supplier(session, s))
    item = await _item(session, s, created_supplier_invoice_id=invoice)
    out = await set_inbox_item_purchase_category(_ctx(session, s), str(item), "expense.equipment.hardware", via="dashboard")
    assert out == {"ok": False, "code": "INBOX_ITEM_EDIT_LOCKED", "details": {"supplier_invoice_id": str(invoice)}}
    assert await _reading(session, item) == READING

  async def test_409_inbox_item_no_reading_for_an_item_without_a_reading_of_its_own_writing_nothing(self, session: AsyncSession) -> None:
    s = await seed(session)
    item = await _item(session, s, extracted=None)
    out = await set_inbox_item_purchase_category(_ctx(session, s), str(item), "expense.equipment.hardware", via="dashboard")
    assert out == {"ok": False, "code": "INBOX_ITEM_NO_READING"}
    assert await _reading(session, item) is None

  async def test_an_empty_reading_object_is_a_reading_and_takes_the_choice(self, session: AsyncSession) -> None:
    # The TS refuses only a falsy extracted_data; an empty object is truthy in JS.
    s = await seed(session)
    item = await _item(session, s, extracted={})
    out = await set_inbox_item_purchase_category(_ctx(session, s), str(item), "expense.equipment.tools", via="dashboard", now=NOW)
    assert out["ok"] is True
    assert await _reading(session, item) == {
      "purchaseCategory": {"code": "expense.equipment.tools", "source": "person", "set_at": NOW_ISO, "set_via": "dashboard"},
    }

  async def test_a_dry_run_previews_naming_the_underlag_by_its_reading_and_writes_nothing(self, session: AsyncSession) -> None:
    s = await seed(session)
    item = await _item(session, s)
    out = await set_inbox_item_purchase_category(_ctx(session, s), str(item), "expense.equipment.hardware", via="api", dry_run=True)
    assert out == {
      "ok": True,
      "dryRun": True,
      "preview": {"inbox_item_id": str(item), "purchase_category_code": "expense.equipment.hardware", "supplier_name": "Clas Ohlson AB"},
    }
    assert await _reading(session, item) == READING

  async def test_a_dry_run_names_the_invoice_number_when_the_reading_has_one_and_leaves_out_what_it_lacks(self, session: AsyncSession) -> None:
    s = await seed(session)
    item = await _item(session, s, {**READING, "supplier": {"name": "  "}, "invoice": {"invoiceNumber": " F-1042 "}})
    out = await set_inbox_item_purchase_category(_ctx(session, s), str(item), None, via="api", dry_run=True)
    assert out == {"ok": True, "dryRun": True, "preview": {"inbox_item_id": str(item), "purchase_category_code": None, "invoice_number": "F-1042"}}

  async def test_stores_the_choice_under_optimistic_concurrency(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed(session)
    item = await _item(session, s)
    spy = Spy(monkeypatch, session)
    out = await set_inbox_item_purchase_category(_ctx(session, s), str(item), "expense.equipment.tools", via="dashboard", now=NOW)
    assert out["ok"] is True and out["data"]["id"] == str(item)
    assert await _reading(session, item) == {
      **READING,
      "purchaseCategory": {"code": "expense.equipment.tools", "source": "person", "set_at": NOW_ISO, "set_via": "dashboard"},
    }
    assert any(st.startswith("UPDATE invoice_inbox_items") and "AND updated_at = " in st for st in spy.statements)

  @RESOLVER_STUB
  async def test_answers_the_stored_choice_as_ditt_val(self, session: AsyncSession) -> None:
    s = await seed(session)
    item = await _item(session, s)
    out = await set_inbox_item_purchase_category(_ctx(session, s), str(item), "expense.equipment.tools", via="dashboard", now=NOW)
    assert out == {
      "ok": True,
      "data": {"id": str(item), "purchase_category": {"code": "expense.equipment.tools", "source": "person", "level": "Ditt val", "version": "pc-2026-10"}},
    }

  async def test_clearing_removes_the_choice(self, session: AsyncSession) -> None:
    s = await seed(session)
    item = await _item(session, s, {**READING, "merchantCategory": "taxi", "purchaseCategory": {"code": "expense.equipment.hardware", "source": "person"}})
    out = await set_inbox_item_purchase_category(_ctx(session, s), str(item), None, via="dashboard")
    assert out["ok"] is True
    assert "purchaseCategory" not in await _reading(session, item)

  @RESOLVER_STUB
  async def test_clearing_answers_the_proposal_again(self, session: AsyncSession) -> None:
    s = await seed(session)
    item = await _item(session, s, {**READING, "merchantCategory": "taxi", "purchaseCategory": {"code": "expense.equipment.hardware", "source": "person"}})
    out = await set_inbox_item_purchase_category(_ctx(session, s), str(item), None, via="dashboard")
    assert out["data"]["purchase_category"]["code"] == "expense.travel.taxi"
    assert out["data"]["purchase_category"]["source"] == "merchant_category"

  async def test_409_inbox_item_edit_conflict_when_the_row_moved_under_the_write(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed(session)
    # Read at 09:00; the touch before the write moves updated_at to the transaction's now().
    item = await _item(session, s, updated_at=datetime(2026, 10, 15, 9, 0, tzinfo=UTC))
    Spy(monkeypatch, session, before=("UPDATE invoice_inbox_items", f"UPDATE invoice_inbox_items SET updated_at = now() WHERE id = '{item}'"))
    out = await set_inbox_item_purchase_category(_ctx(session, s), str(item), "expense.equipment.hardware", via="dashboard")
    assert out == {"ok": False, "code": "INBOX_ITEM_EDIT_CONFLICT"}
    assert await _reading(session, item) == READING

  async def test_reports_a_failed_read_or_write_as_unknown_error(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed(session)
    item = await _item(session, s)
    Spy(monkeypatch, session, fail="SELECT")
    out = await set_inbox_item_purchase_category(_ctx(session, s), str(item), "expense.equipment.hardware", via="dashboard")
    assert (out["ok"], out["code"]) == (False, "UNKNOWN_ERROR")
    Spy(monkeypatch, session, fail="UPDATE invoice_inbox_items")
    out = await set_inbox_item_purchase_category(_ctx(session, s), str(item), "expense.equipment.hardware", via="dashboard")
    assert (out["ok"], out["code"]) == (False, "UNKNOWN_ERROR")


@pytest.mark.asyncio
class TestEveryTime:
  """setInboxItemPurchaseCategory with every_time ("varje gång")."""

  async def test_409_inbox_item_no_supplier_without_a_matched_supplier_writing_nothing(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed(session)
    item = await _item(session, s)
    spy = Spy(monkeypatch, session)
    out = await set_inbox_item_purchase_category(_ctx(session, s), str(item), "expense.equipment.tools", via="dashboard", every_time=True)
    assert out == {"ok": False, "code": "INBOX_ITEM_NO_SUPPLIER"}
    assert spy.writes() == []

  async def test_stores_the_instruction_on_the_matched_supplier_then_the_choice_on_the_item(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seed(session)
    supplier = await _supplier(session, s)
    item = await _item(session, s, matched_supplier_id=supplier)
    spy = Spy(monkeypatch, session)
    out = await set_inbox_item_purchase_category(_ctx(session, s), str(item), "expense.equipment.tools", via="dashboard", every_time=True, now=NOW)
    assert out["ok"] is True
    assert await _instruction(session, supplier) == "expense.equipment.tools"
    assert (await _reading(session, item))["purchaseCategory"] == {
      "code": "expense.equipment.tools",
      "source": "person",
      "set_at": NOW_ISO,
      "set_via": "dashboard",
    }
    assert spy.writes() == ["suppliers", "invoice_inbox_items"]

  @RESOLVER_STUB
  async def test_answers_the_choice_as_ditt_val(self, session: AsyncSession) -> None:
    s = await seed(session)
    supplier = await _supplier(session, s)
    item = await _item(session, s, matched_supplier_id=supplier)
    out = await set_inbox_item_purchase_category(_ctx(session, s), str(item), "expense.equipment.tools", via="dashboard", every_time=True, now=NOW)
    assert out == {
      "ok": True,
      "data": {"id": str(item), "purchase_category": {"code": "expense.equipment.tools", "source": "person", "level": "Ditt val", "version": "pc-2026-10"}},
    }

  async def test_with_code_null_removes_the_instruction_and_the_items_choice(self, session: AsyncSession) -> None:
    s = await seed(session)
    supplier = await _supplier(session, s)
    item = await _item(session, s, {**READING, "purchaseCategory": {"code": "expense.equipment.hardware", "source": "person"}}, matched_supplier_id=supplier)
    out = await set_inbox_item_purchase_category(_ctx(session, s), str(item), None, via="api", every_time=True)
    assert out["ok"] is True
    assert await _instruction(session, supplier) is None
    assert "purchaseCategory" not in await _reading(session, item)

  async def test_without_every_time_leaves_the_supplier_alone(self, session: AsyncSession) -> None:
    s = await seed(session)
    supplier = await _supplier(session, s)
    item = await _item(session, s, matched_supplier_id=supplier)
    await set_inbox_item_purchase_category(_ctx(session, s), str(item), "expense.equipment.tools", via="dashboard", every_time=False)
    assert await _instruction(session, supplier) == "expense.equipment.hardware"

  async def test_409_inbox_item_no_supplier_when_the_supplier_write_matches_no_row_before_the_item_is_touched(self, session: AsyncSession) -> None:
    s = await seed(session)
    other = await seed(session)
    foreign = await _supplier(session, other)
    item = await _item(session, s, matched_supplier_id=foreign)
    out = await set_inbox_item_purchase_category(_ctx(session, s), str(item), "expense.equipment.tools", via="dashboard", every_time=True)
    assert out == {"ok": False, "code": "INBOX_ITEM_NO_SUPPLIER"}
    assert await _reading(session, item) == READING
    assert await _instruction(session, foreign) == "expense.equipment.hardware"

  async def test_reports_a_failed_supplier_write_as_unknown_error_before_the_item_is_touched(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seed(session)
    supplier = await _supplier(session, s)
    item = await _item(session, s, matched_supplier_id=supplier)
    Spy(monkeypatch, session, fail="UPDATE suppliers")
    out = await set_inbox_item_purchase_category(_ctx(session, s), str(item), "expense.equipment.tools", via="dashboard", every_time=True)
    assert (out["ok"], out["code"]) == (False, "UNKNOWN_ERROR")
    assert await _reading(session, item) == READING

  async def test_a_dry_run_carries_the_underlags_document_so_the_proposal_can_show_it(self, session: AsyncSession) -> None:
    s = await seed(session)
    doc = await insert_doc(session, s)
    item = await _item(session, s, document_id=doc)
    out = await set_inbox_item_purchase_category(_ctx(session, s), str(item), "expense.equipment.tools", via="api", dry_run=True)
    assert out["dryRun"] is True
    assert (out["preview"]["inbox_item_id"], out["preview"]["document_id"]) == (str(item), str(doc))

  async def test_a_dry_run_names_the_supplier_it_would_instruct_as_the_register_has_it_and_writes_nothing(self, session: AsyncSession) -> None:
    s = await seed(session)
    supplier = await _supplier(session, s, name="Clas Ohlson")
    item = await _item(session, s, matched_supplier_id=supplier)
    out = await set_inbox_item_purchase_category(_ctx(session, s), str(item), "expense.equipment.tools", via="api", every_time=True, dry_run=True)
    assert out == {
      "ok": True,
      "dryRun": True,
      "preview": {
        "inbox_item_id": str(item),
        "purchase_category_code": "expense.equipment.tools",
        "supplier_name": "Clas Ohlson AB",
        "every_time": True,
        "supplier_id": str(supplier),
        "matched_supplier_name": "Clas Ohlson",
      },
    }
    assert await _instruction(session, supplier) == "expense.equipment.hardware"

  async def test_a_dry_run_refuses_inbox_item_no_supplier_when_the_matched_supplier_is_gone_from_the_register(self, session: AsyncSession) -> None:
    s = await seed(session)
    other = await seed(session)
    item = await _item(session, s, matched_supplier_id=await _supplier(session, other))
    out = await set_inbox_item_purchase_category(_ctx(session, s), str(item), "expense.equipment.tools", via="api", every_time=True, dry_run=True)
    assert out == {"ok": False, "code": "INBOX_ITEM_NO_SUPPLIER"}


@pytest.mark.asyncio
class TestPinnedSupplier:
  """setInboxItemPurchaseCategory with a pinned supplier (expected_supplier_id)."""

  async def test_writes_the_instruction_and_the_choice_while_the_item_is_still_matched_to_it(self, session: AsyncSession) -> None:
    s = await seed(session)
    supplier = await _supplier(session, s)
    item = await _item(session, s, matched_supplier_id=supplier)
    out = await set_inbox_item_purchase_category(
      _ctx(session, s), str(item), "expense.equipment.tools", via="approval", every_time=True, expected_supplier_id=str(supplier), now=NOW
    )
    assert out["ok"] is True
    assert await _instruction(session, supplier) == "expense.equipment.tools"
    stored = (await _reading(session, item))["purchaseCategory"]
    assert (stored["code"], stored["set_via"]) == ("expense.equipment.tools", "approval")

  async def test_409_inbox_item_supplier_changed_when_the_item_has_been_matched_to_another_supplier_writing_nothing(self, session: AsyncSession) -> None:
    s = await seed(session)
    supplier, other = await _supplier(session, s), await _supplier(session, s, name="Annan AB")
    item = await _item(session, s, matched_supplier_id=other)
    out = await set_inbox_item_purchase_category(
      _ctx(session, s), str(item), "expense.equipment.tools", via="approval", every_time=True, expected_supplier_id=str(supplier)
    )
    assert out == {
      "ok": False,
      "code": "INBOX_ITEM_SUPPLIER_CHANGED",
      "details": {"expected_supplier_id": str(supplier), "matched_supplier_id": str(other)},
    }
    assert await _instruction(session, supplier) == "expense.equipment.hardware"
    assert await _instruction(session, other) == "expense.equipment.hardware"
    assert await _reading(session, item) == READING

  async def test_409_inbox_item_supplier_changed_when_the_item_lost_its_supplier_writing_nothing(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seed(session)
    supplier = await _supplier(session, s)
    item = await _item(session, s)
    spy = Spy(monkeypatch, session)
    out = await set_inbox_item_purchase_category(
      _ctx(session, s), str(item), "expense.equipment.tools", via="approval", every_time=True, expected_supplier_id=str(supplier)
    )
    assert (out["ok"], out["code"]) == (False, "INBOX_ITEM_SUPPLIER_CHANGED")
    assert spy.writes() == []
