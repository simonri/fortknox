"""Ports of the inventeringslista route tests of bookkeeping.api.13:

- src/app/api/bookkeeping/inventory-counts/__tests__/route.test.ts (8)
- src/app/api/bookkeeping/inventory-counts/[id]/__tests__/route.test.ts (17): one count, signing, BankID and booking

The register is the closing module's and stubbed here; the TS mocked the same functions. The PDF route has no TS test
and gets one here."""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.closing import stock_count as register
from api.closing.stock_count import StockCountError
from api.models.user import User
from api.settings import settings
from api.tests.bookkeeping.conftest import anonymous, answers, error_code
from fastapi import FastAPI

pytestmark = pytest.mark.asyncio

BASE = "/bookkeeping/inventory-counts"
COUNT = f"{BASE}/count-1"
PERIOD_ID = "3f6c2a1e-8b4d-4c2e-9a71-5d0e6b7c8a90"
BODY = {"fiscal_period_id": PERIOD_ID, "count_date": "2026-12-31", "rows": [{"description": "Kaffe", "quantity": 10, "unit_cost": 100}]}


@pytest.fixture(autouse=True)
def rollout(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", "*")


class TestList:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    listed = answers(monkeypatch, register, "list_stock_counts", [])
    assert (await anonymous(app, "GET", BASE)).status_code == 401
    assert listed == []

  async def test_is_closed_for_a_company_outside_bolaget_company_ids(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", "another-company")
    res = await client.get(BASE)
    assert res.status_code == 404
    assert error_code(res) == "STOCK_COUNT_DISABLED"

  async def test_returns_400_for_a_malformed_fiscal_year_id(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get(BASE, params={"fiscal_period_id": "nope"})).status_code == 400

  async def test_lists_the_counts_of_one_fiscal_year(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    listed = answers(monkeypatch, register, "list_stock_counts", [{"id": "count-1", "total_value": 900, "row_count": 1}])
    res = await client.get(BASE, params={"fiscal_period_id": PERIOD_ID})
    assert res.status_code == 200
    assert len(res.json()["data"]["counts"]) == 1
    assert listed == [(company, {"fiscal_period_id": PERIOD_ID})]


class TestCreate:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    created = answers(monkeypatch, register, "create_stock_count")
    assert (await anonymous(app, "POST", BASE, json=BODY)).status_code == 401
    assert created == []

  @pytest.mark.parametrize(
    "row",
    [
      {"description": "X", "quantity": -1, "unit_cost": 1},
      {"description": "X", "quantity": 1, "unit_cost": 1, "write_down_percent": 120},
      {"description": "", "quantity": 1, "unit_cost": 1},
    ],
  )
  async def test_returns_400_for_a_negative_quantity_a_write_down_over_100_percent_or_a_missing_description(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch, row: dict[str, Any]
  ) -> None:
    created = answers(monkeypatch, register, "create_stock_count")
    assert (await client.post(BASE, json={**BODY, "rows": [row]})).status_code == 400
    assert created == []

  async def test_answers_the_roll_forward_refusal_in_swedish(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, register, "create_stock_count", StockCountError("STOCK_COUNT_ROLL_FORWARD_REQUIRED"))
    res = await client.post(BASE, json={**BODY, "count_date": "2027-01-04"})
    assert res.status_code == 400
    assert error_code(res) == "STOCK_COUNT_ROLL_FORWARD_REQUIRED"
    assert "balansdagen" in res.json()["error"]["message"]

  async def test_makes_the_draft(self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    created = answers(monkeypatch, register, "create_stock_count", {"id": "count-1", "status": "draft"})
    res = await client.post(BASE, json=BODY)
    assert res.status_code == 201
    assert res.json()["data"]["id"] == "count-1"
    [(company_id, user_id, input_)] = created
    assert (company_id, user_id, input_["fiscal_period_id"]) == (company, user.id, PERIOD_ID)


class TestGet:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", COUNT)).status_code == 401

  async def test_returns_404_for_a_count_that_is_not_the_companys(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, register, "get_stock_count", StockCountError("STOCK_COUNT_NOT_FOUND"))
    res = await client.get(COUNT)
    assert res.status_code == 404
    assert error_code(res) == "STOCK_COUNT_NOT_FOUND"

  async def test_answers_a_signed_count_with_the_booking_it_would_make(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    answers(monkeypatch, register, "get_stock_count", {"id": "count-1", "status": "signed"})
    answers(monkeypatch, register, "preview_stock_count_booking", {"adjustments": [{"adjustment": 200}]})
    res = await client.get(COUNT)
    assert res.status_code == 200
    assert res.json()["data"]["booking"]["adjustments"][0]["adjustment"] == 200

  async def test_answers_a_draft_without_a_booking(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, register, "get_stock_count", {"id": "count-1", "status": "draft"})
    previewed = answers(monkeypatch, register, "preview_stock_count_booking")
    assert (await client.get(COUNT)).json()["data"]["booking"] is None
    assert previewed == []


class TestPutAndDelete:
  BODY = {"fiscal_period_id": PERIOD_ID, "count_date": "2026-12-31", "rows": []}

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "PUT", COUNT, json=self.BODY)).status_code == 401
    assert (await anonymous(app, "DELETE", COUNT)).status_code == 401

  async def test_returns_400_for_a_body_without_rows(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    updated = answers(monkeypatch, register, "update_stock_count")
    assert (await client.put(COUNT, json={"fiscal_period_id": PERIOD_ID})).status_code == 400
    assert updated == []

  async def test_returns_409_for_a_signed_count(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, register, "update_stock_count", StockCountError("STOCK_COUNT_LOCKED"))
    res = await client.put(COUNT, json=self.BODY)
    assert res.status_code == 409
    assert error_code(res) == "STOCK_COUNT_LOCKED"

  async def test_changes_and_deletes_a_draft(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, register, "update_stock_count", {"id": "count-1"})
    assert (await client.put(COUNT, json=self.BODY)).status_code == 200
    deleted = answers(monkeypatch, register, "delete_stock_count")
    res = await client.delete(COUNT)
    assert res.status_code == 200
    assert res.json()["data"] == {"id": "count-1", "deleted": True}
    assert deleted == [(company, "count-1")]


class TestSign:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", f"{COUNT}/sign")).status_code == 401

  async def test_returns_400_without_a_name_or_with_a_malformed_day(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    signed = answers(monkeypatch, register, "sign_stock_count_manually")
    unnamed = await client.post(f"{COUNT}/sign", data={"signed_on": "2027-01-03"})
    assert unnamed.status_code == 400
    assert [i["field"] for i in unnamed.json()["error"]["details"]["issues"]] == ["signer_name"]
    assert (await client.post(f"{COUNT}/sign", data={"signer_name": "Anna", "signed_on": "3 jan"})).status_code == 400
    not_a_form = await client.post(f"{COUNT}/sign", json={"signer_name": "Anna", "signed_on": "2027-01-03"})
    assert not_a_form.status_code == 400
    assert not_a_form.json()["error"]["details"] == {"reason": "multipart form expected"}
    assert signed == []

  async def test_signs_by_hand(self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    signed = answers(monkeypatch, register, "sign_stock_count_manually", {"id": "count-1", "status": "signed"})
    fields = {"signer_name": "Anna Svensson", "signed_on": "2027-01-03"}
    assert (await client.post(f"{COUNT}/sign", data=fields)).status_code == 200
    scan = {"file": ("lista.pdf", b"%PDF", "application/octet-stream")}
    assert (await client.post(f"{COUNT}/sign", data=fields, files=scan)).status_code == 200
    assert signed == [
      (company, user.id, "count-1", {**fields, "file": None}),
      (company, user.id, "count-1", {**fields, "file": {"name": "lista.pdf", "buffer": b"%PDF", "type": "application/pdf"}}),
    ]


class TestBankId:
  async def test_returns_400_without_a_signer_name(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(f"{COUNT}/bankid", json={})).status_code == 400

  async def test_passes_the_signing_refusal_through(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, register, "request_stock_count_bankid_signature", OperationOutcome(ok=False, code="SIGNING_UNAVAILABLE"))
    assert error_code(await client.post(f"{COUNT}/bankid", json={"signer_name": "Anna"})) == "SIGNING_UNAVAILABLE"

  async def test_answers_the_created_request(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    data = {"signing_request_id": "sr-1", "signers": [{"url": "https://app/signera/x"}]}
    requested = answers(monkeypatch, register, "request_stock_count_bankid_signature", OperationOutcome(ok=True, data=data))
    res = await client.post(f"{COUNT}/bankid", json={"signer_name": "Anna"})
    assert res.status_code == 201
    assert res.json()["data"]["signing_request_id"] == "sr-1"
    assert requested == [("count-1", {"signer_name": "Anna", "email": None})]


class TestBook:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", f"{COUNT}/book")).status_code == 401

  async def test_returns_409_for_an_unsigned_count(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, register, "book_stock_count", StockCountError("STOCK_COUNT_NOT_SIGNED"))
    assert (await client.post(f"{COUNT}/book")).status_code == 409

  async def test_books_and_answers_the_verifikat(self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    count = {"id": "count-1", "status": "booked"}
    result = {"count": count, "entry": {"id": "je-1", "voucher_series": "A", "voucher_number": 42}, "preview": {"adjustments": []}}
    booked = answers(monkeypatch, register, "book_stock_count", result, {**result, "entry": None})
    res = await client.post(f"{COUNT}/book")
    assert res.status_code == 200
    assert res.json()["data"] == {"count": count, "adjustments": [], "journal_entry_id": "je-1", "voucher_series": "A", "voucher_number": 42}
    assert booked == [(company, user.id, "count-1")]
    nothing = (await client.post(f"{COUNT}/book")).json()["data"]
    assert (nothing["journal_entry_id"], nothing["voucher_series"], nothing["voucher_number"]) == (None, None, None)


class TestPdf:
  async def test_answers_the_list_as_a_pdf_named_by_the_balansdag(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    count = {"id": "count-1", "status": "draft", "balance_date": "2026-12-31"}
    answers(monkeypatch, register, "get_stock_count", count)
    rendered = answers(monkeypatch, register, "render_stock_count_pdf_for", b"%PDF-1.7")
    res = await client.get(f"{COUNT}/pdf")
    assert res.status_code == 200
    assert res.content == b"%PDF-1.7"
    assert res.headers["content-type"] == "application/pdf"
    assert 'filename="Inventeringslista_2026-12-31.pdf"' in res.headers["content-disposition"]
    assert rendered == [(company, count)]
