"""The supplier payment batch operations (src/lib/operations/supplier-payment-batches.ts) called as a door calls them, on real rows. Their TS
tests go through the v1 routes and the MCP server, which public_api and mcp port; the rules themselves are covered by
tests/banking/test_payments_batch_service.py and tests/purchasing/test_payment_batch_routes.py."""

import hashlib
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.operations.supplier_payment_batches import (
  SUPPLIER_PAYMENT_BATCHES_CANCEL,
  SUPPLIER_PAYMENT_BATCHES_CREATE,
  SUPPLIER_PAYMENT_BATCHES_FILE,
  SUPPLIER_PAYMENT_BATCHES_GET,
  SUPPLIER_PAYMENT_BATCHES_LIST,
  SUPPLIER_PAYMENT_BATCHES_PREVIEW,
)
from api.operations.types import Operation, OperationOutcome
from api.public_v1 import service as public_v1
from api.tests.banking.conftest import replica
from api.tests.banking.test_payments_batch_service import SVEA, insert_invoice, set_company
from api.tests.documents.conftest import fake_while_stubbed
from api.tests.operations.door import Door
from api.tests.purchasing.conftest import company as company
from api.tests.salary.test_list_runs import _decode, _encode
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FILE_PATH = "/api/v1/companies/{companyId}/supplier-payment-batches/{supplier_payment_batch_id}/file"
PAYEE = {"type": "bankgiro", "label": "BG 5050-1055"}
REFERENCE = {"type": "invoice_number", "value": "CD3014794407"}


@pytest.fixture(autouse=True)
def cursor_codec(monkeypatch: pytest.MonkeyPatch) -> None:
  def next_cursor(rows: list[dict[str, Any]], limit: int) -> str | None:
    return _encode(rows[limit - 1]) if len(rows) > limit else None

  fake_while_stubbed(monkeypatch, public_v1, "decode_default_cursor", _decode)
  fake_while_stubbed(monkeypatch, public_v1, "next_cursor_from_page", next_cursor)


@pytest_asyncio.fixture
async def door(session: AsyncSession, company: UUID, user: User) -> Door:
  await set_company(session, company)
  return Door(session, company, user.id)


def refused(operation: Operation, outcome: OperationOutcome, code: str) -> None:
  assert (outcome.ok, outcome.code) == (False, code)
  assert code in operation.error_codes


async def invoice(door: Door, **columns: Any) -> str:
  return await insert_invoice(door.session, door.company_id, door.user_id, **columns)


async def created(door: Door, *invoices: str) -> dict[str, Any]:
  outcome = await door.call(SUPPLIER_PAYMENT_BATCHES_CREATE, {"items": [{"supplier_invoice_id": id_} for id_ in invoices]})
  assert (outcome.ok, outcome.created) == (True, True)
  return outcome.data


async def batch_count(door: Door) -> int:
  return (await door.session.execute(text("SELECT count(*) FROM supplier_payment_batches WHERE company_id = :c"), {"c": door.company_id})).scalar_one()


def batch_id(batch: dict[str, Any]) -> dict[str, Any]:
  return {"supplier_payment_batch_id": batch["supplier_payment_batch_id"]}


class TestPreview:
  async def test_answers_what_would_be_paid_and_what_is_left_out(self, door: Door) -> None:
    id_, unknown = await invoice(door), str(uuid4())
    outcome = await door.call(SUPPLIER_PAYMENT_BATCHES_PREVIEW, {"supplier_invoice_ids": [id_, unknown]})
    assert outcome.data == {
      "eligible": [
        {
          "supplier_invoice_id": id_,
          "supplier_name": "Derome Bygg & Industri AB",
          "supplier_invoice_number": "CD3014794407",
          "amount": 737.5,
          "payment_date": "2099-08-20",
          "payee": PAYEE,
          "reference": REFERENCE,
          "warnings": [],
          "active_supplier_payment_batch_id": None,
        }
      ],
      "excluded": [{"supplier_invoice_id": unknown, "reason": "not_found"}],
      "format": "pain001",
      "total_amount": 737.5,
      "currency": "SEK",
      "debtor_ok": True,
      "debtor_missing": None,
      "debtor_account": None,
    }
    assert await batch_count(door) == 0

  async def test_names_the_batch_an_invoice_is_already_in(self, door: Door) -> None:
    id_ = await invoice(door)
    batch = await created(door, id_)
    (line,) = (await door.call(SUPPLIER_PAYMENT_BATCHES_PREVIEW, {"supplier_invoice_ids": [id_]})).data["eligible"]
    assert (line["warnings"], line["active_supplier_payment_batch_id"]) == (["already_batched"], batch["supplier_payment_batch_id"])

  async def test_names_the_paying_account_that_lacks_its_iban(self, door: Door) -> None:
    await set_company(door.session, door.company_id, iban=None, bic=None)
    outcome = await door.call(SUPPLIER_PAYMENT_BATCHES_PREVIEW, {"supplier_invoice_ids": [await invoice(door)]})
    assert (outcome.data["debtor_ok"], outcome.data["debtor_missing"]) == (False, "iban")
    assert set(outcome.data["debtor_account"]) == {"cash_account_id", "name", "ledger_account", "iban_last4"}


class TestCreate:
  async def test_answers_the_batch_and_where_its_file_is(self, door: Door) -> None:
    batch = await created(door, await invoice(door))
    short, day = batch["supplier_payment_batch_id"].replace("-", "")[:8], batch["created_at"][:10].replace("-", "")
    assert {key: batch[key] for key in ("format", "status", "currency", "total_amount", "item_count", "file")} == {
      "format": "pain001",
      "status": "created",
      "currency": "SEK",
      "total_amount": 737.5,
      "item_count": 1,
      "file": {"filename": f"betalfil_{day}_{short}.xml", "download": FILE_PATH},
    }

  async def test_a_staged_create_pays_only_the_payee_the_approver_saw(self, door: Door) -> None:
    body = {"items": [{"supplier_invoice_id": await invoice(door)}]}
    dry = await door.call(SUPPLIER_PAYMENT_BATCHES_CREATE, body, dry_run=True)
    assert await batch_count(door) == 0
    mcp = SUPPLIER_PAYMENT_BATCHES_CREATE.mcp
    assert mcp is not None
    assert mcp.stage is not None
    assert mcp.stage.pin_params is not None
    staged = mcp.stage.pin_params(body, dry.preview)
    assert "50501055" not in str(staged)

    await door.session.execute(text("UPDATE suppliers SET bankgiro = '991-2346' WHERE company_id = :c"), {"c": door.company_id})
    refused(SUPPLIER_PAYMENT_BATCHES_CREATE, await door.call(SUPPLIER_PAYMENT_BATCHES_CREATE, staged), "SI_BATCH_PAYEE_CHANGED")
    assert await batch_count(door) == 0

    await door.session.execute(text("UPDATE suppliers SET bankgiro = '5050-1055' WHERE company_id = :c"), {"c": door.company_id})
    assert (await door.call(SUPPLIER_PAYMENT_BATCHES_CREATE, staged)).ok is True

  async def test_refuses_an_invoice_already_in_a_batch_until_confirmed(self, door: Door) -> None:
    id_ = await invoice(door)
    await created(door, id_)
    body = {"items": [{"supplier_invoice_id": id_}]}
    refused(SUPPLIER_PAYMENT_BATCHES_CREATE, await door.call(SUPPLIER_PAYMENT_BATCHES_CREATE, body), "SI_BATCH_DUPLICATE_INVOICE")
    assert (await door.call(SUPPLIER_PAYMENT_BATCHES_CREATE, {**body, "confirm_already_batched": True})).ok is True


class TestRead:
  async def test_lists_newest_first_a_page_at_a_time_with_what_is_settled(self, door: Door) -> None:
    paid, open_ = await invoice(door), await invoice(door)
    older = await created(door, paid, open_)
    newer = await created(door, await invoice(door))
    async with replica(door.session):  # a batch is an immutable snapshot
      await door.session.execute(
        text("UPDATE supplier_payment_batches SET created_at = created_at - interval '1 day' WHERE id = CAST(:id AS uuid)"),
        {"id": older["supplier_payment_batch_id"]},
      )
    await door.session.execute(text("UPDATE supplier_invoices SET remaining_amount = 0.005 WHERE id = CAST(:id AS uuid)"), {"id": paid})
    first = (await door.call(SUPPLIER_PAYMENT_BATCHES_LIST, {"limit": "1"})).data
    assert [batch["supplier_payment_batch_id"] for batch in first["supplier_payment_batches"]] == [newer["supplier_payment_batch_id"]]
    second = (await door.call(SUPPLIER_PAYMENT_BATCHES_LIST, {"limit": 1, "cursor": first["next_cursor"]})).data
    assert second["next_cursor"] is None
    (batch,) = second["supplier_payment_batches"]
    assert batch["supplier_payment_batch_id"] == older["supplier_payment_batch_id"]
    assert (batch["item_count"], batch["settled_count"], batch["total_amount"], batch["download_count"]) == (2, 1, 1475, 0)
    assert set(batch["supplier_invoice_ids"]) == {paid, open_}

  async def test_reads_one_batch_with_the_debtors_iban_masked(self, door: Door) -> None:
    id_ = await invoice(door)
    batch = await created(door, id_)
    data = (await door.call(SUPPLIER_PAYMENT_BATCHES_GET, batch_id(batch))).data
    assert data["debtor"] == {"name": "Testbolaget AB", "iban": "SE35 **** 0003", "bic": "ESSESESS"}
    assert data["file"] == {**batch["file"], "content_type": "application/xml", "available": True}
    assert (data["settled_count"], data["supplier_invoice_ids"]) == (0, [id_])
    (item,) = data["items"]
    assert item.pop("supplier_payment_batch_item_id")
    arrival = item.pop("arrival_number")
    assert arrival is None or isinstance(arrival, int)
    assert item == {
      "supplier_invoice_id": id_,
      "supplier_invoice_number": "CD3014794407",
      "amount": 737.5,
      "payment_date": "2099-08-20",
      "payee_name": "Derome Bygg & Industri AB",
      "payee": PAYEE,
      "reference": REFERENCE,
      "invoice_status": "approved",
      "remaining_amount": 737.5,
      "settled": False,
    }

  async def test_a_line_is_settled_at_half_an_ore_left(self, door: Door) -> None:
    id_ = await invoice(door)
    batch = await created(door, id_)
    await door.session.execute(text("UPDATE supplier_invoices SET status = 'paid', remaining_amount = 0.005 WHERE id = CAST(:id AS uuid)"), {"id": id_})
    data = (await door.call(SUPPLIER_PAYMENT_BATCHES_GET, batch_id(batch))).data
    assert (data["settled_count"], data["items"][0]["settled"], data["items"][0]["invoice_status"]) == (1, True, "paid")

  async def test_another_companys_batch_is_not_found(self, door: Door, user: User) -> None:
    batch = await created(door, await invoice(door))
    other = Door(door.session, await make_company(door.session, user, name="Annat AB", active=False), door.user_id)
    for operation in (SUPPLIER_PAYMENT_BATCHES_GET, SUPPLIER_PAYMENT_BATCHES_FILE, SUPPLIER_PAYMENT_BATCHES_CANCEL):
      refused(operation, await other.call(operation, batch_id(batch)), "SI_BATCH_NOT_FOUND")
    assert (await other.call(SUPPLIER_PAYMENT_BATCHES_LIST, {})).data == {"supplier_payment_batches": [], "next_cursor": None}


class TestFile:
  async def test_answers_the_same_file_each_time_and_counts_the_downloads(self, door: Door) -> None:
    batch = await created(door, await invoice(door))
    first = (await door.call(SUPPLIER_PAYMENT_BATCHES_FILE, batch_id(batch))).data
    second = (await door.call(SUPPLIER_PAYMENT_BATCHES_FILE, batch_id(batch))).data
    assert (first["content_type"], first["charset"], first["filename"]) == ("application/xml", "utf-8", batch["file"]["filename"])
    assert first["sha256"] == hashlib.sha256(first["content"].encode()).hexdigest()
    assert f"<MsgId>{batch['msg_id']}</MsgId>" in first["content"]
    assert (first["download_count"], second) == (1, {**first, "download_count": 2})

  async def test_a_svea_company_gets_bankgirots_file(self, door: Door) -> None:
    await set_company(door.session, door.company_id, **SVEA)
    batch = await created(door, await invoice(door))
    data = (await door.call(SUPPLIER_PAYMENT_BATCHES_FILE, batch_id(batch))).data
    assert (batch["format"], data["format"], data["content_type"], data["charset"]) == ("bg_lb", "bg_lb", "text/plain", "iso-8859-1")
    assert data["sha256"] == hashlib.sha256(data["content"].encode("iso-8859-1")).hexdigest()
    assert (await door.call(SUPPLIER_PAYMENT_BATCHES_GET, batch_id(batch))).data["file"]["content_type"] == "text/plain"


class TestCancel:
  async def test_cancels_once_and_the_file_is_no_longer_served(self, door: Door) -> None:
    batch = await created(door, await invoice(door))
    dry = await door.call(SUPPLIER_PAYMENT_BATCHES_CANCEL, batch_id(batch), dry_run=True)
    assert dry.preview["status"] == {"from": "created", "to": "cancelled"}
    outcome = await door.call(SUPPLIER_PAYMENT_BATCHES_CANCEL, batch_id(batch))
    assert outcome.data["cancelled_at"] is not None
    assert outcome.data == {**batch_id(batch), "status": "cancelled", "cancelled_at": outcome.data["cancelled_at"]}
    refused(SUPPLIER_PAYMENT_BATCHES_CANCEL, await door.call(SUPPLIER_PAYMENT_BATCHES_CANCEL, batch_id(batch)), "SI_BATCH_ALREADY_CANCELLED")
    refused(SUPPLIER_PAYMENT_BATCHES_FILE, await door.call(SUPPLIER_PAYMENT_BATCHES_FILE, batch_id(batch)), "SI_BATCH_CANCELLED")
    data = (await door.call(SUPPLIER_PAYMENT_BATCHES_GET, batch_id(batch))).data
    assert (data["status"], data["file"]["available"]) == ("cancelled", False)
