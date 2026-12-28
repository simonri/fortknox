"""Port of src/app/api/bolaget/capital/__tests__/routes.test.ts (24): dividends, KU31, tillskott and capital changes."""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.corporate.capital import capital_changes, contributions, dividends, ku31, view
from api.tests.bookkeeping.conftest import anonymous, answers, error_code
from api.tests.corporate.conftest import done, outside_the_rollout, preview, refused, status
from fastapi import FastAPI

pytestmark = pytest.mark.asyncio

BASE = "/bolaget/capital"
DIVIDENDS = f"{BASE}/dividends"
DIVIDEND = "22222222-2222-4222-8222-222222222222"
CHANGE = "33333333-3333-4333-8333-333333333333"
ENTRY = "44444444-4444-4444-8444-444444444444"
BOOK = f"{DIVIDENDS}/{DIVIDEND}/book"
PAY = f"{DIVIDENDS}/{DIVIDEND}/pay"
CHANGE_BOOK = f"{BASE}/changes/{CHANGE}/book"
KU31 = f"{BASE}/ku31/2026"


class TestCapital:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    loaded = answers(monkeypatch, view, "load_capital_view")
    assert (await anonymous(app, "GET", BASE)).status_code == 401
    assert loaded == []

  async def test_answers_404_outside_the_rollout(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    outside_the_rollout(monkeypatch)
    assert await status(client, "GET", BASE) == 404

  async def test_answers_the_events_the_dividend_years_and_whether_ku31_may_be_downloaded(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    paid = {"dividend_id": DIVIDEND, "payment_date": "2026-05-15", "status": "paid", "holders": []}
    cancelled = {"dividend_id": "x", "payment_date": "2025-05-15", "status": "cancelled", "holders": []}
    answers(monkeypatch, view, "load_capital_view", {"dividends": [paid, cancelled], "contributions": [], "capital_changes": []})
    res = await client.get(BASE)
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["dividend_years"] == [2026]
    assert data["can_download_ku31"] is True


class TestDividends:
  VALID = {"decided_on": "2026-05-01", "decided_by": "arsstamma", "amount_per_share": 100}

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", DIVIDENDS, json=self.VALID)).status_code == 401

  async def test_refuses_an_unknown_body_field_or_a_styrelse_decision(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a stämma decides a dividend."""
    created = answers(monkeypatch, dividends, "create_dividend")
    assert await status(client, "POST", DIVIDENDS, {**self.VALID, "extra": 1}) == 400
    assert await status(client, "POST", DIVIDENDS, {**self.VALID, "decided_by": "styrelse"}) == 400
    assert created == []

  async def test_previews_with_dry_run_and_records_with_201(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = done({"dividend_id": DIVIDEND, "status": "decided", "total_amount": 100000}, created=True)
    created = answers(monkeypatch, dividends, "create_dividend", preview({"total_amount": 100000}), recorded)
    res = await client.post(DIVIDENDS, params={"dry_run": "true"}, json=self.VALID)
    assert res.status_code == 200
    assert res.json()["data"]["total_amount"] == 100000
    assert created[0][-1] == {"dry_run": True}
    assert await status(client, "POST", DIVIDENDS, self.VALID) == 201
    assert created[1][-1] == {"dry_run": False}

  async def test_maps_a_refusal_to_its_code(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, dividends, "create_dividend", refused("DIVIDEND_NO_HOLDERS"))
    res = await client.post(DIVIDENDS, json=self.VALID)
    assert res.status_code == 409
    assert error_code(res) == "DIVIDEND_NO_HOLDERS"


class TestBookAndPay:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", BOOK, json={})).status_code == 401
    assert (await anonymous(app, "POST", PAY, json={})).status_code == 401

  async def test_answers_404_for_a_malformed_id_and_for_a_dividend_not_found(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    booked = answers(monkeypatch, dividends, "book_dividend", refused("DIVIDEND_NOT_FOUND"))
    assert await status(client, "POST", f"{DIVIDENDS}/nope/book", {}) == 404
    assert booked == []
    assert await status(client, "POST", BOOK, {}) == 404

  async def test_refuses_a_bad_source_account_or_bank_account(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert await status(client, "POST", BOOK, {"source_account": "2099"}) == 400
    assert await status(client, "POST", PAY, {"bank_account": "2898"}) == 400

  async def test_refuses_a_dividend_above_the_fritt_eget_kapital_with_409(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    answers(monkeypatch, dividends, "book_dividend", refused("DIVIDEND_EXCEEDS_FREE_EQUITY", details={"available": 10}))
    res = await client.post(BOOK, json={})
    assert res.status_code == 409
    assert error_code(res) == "DIVIDEND_EXCEEDS_FREE_EQUITY"

  async def test_books_and_pays_with_the_id_from_the_path(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    booked = answers(monkeypatch, dividends, "book_dividend", done({"dividend_id": DIVIDEND, "status": "booked", "decision_entry_id": ENTRY}))
    paid = answers(monkeypatch, dividends, "pay_dividend", done({"dividend_id": DIVIDEND, "status": "paid", "payout_entry_id": ENTRY}))
    assert await status(client, "POST", BOOK, {"source_account": "2098"}) == 200
    assert booked[0][0] == {"source_account": "2098", "dividend_id": DIVIDEND}
    assert await status(client, "POST", PAY, {"journal_entry_id": ENTRY}) == 200
    assert paid[0][0] == {"journal_entry_id": ENTRY, "dividend_id": DIVIDEND}


class TestLedgerDividends:
  URL = f"{DIVIDENDS}/ledger"
  VALID: dict[str, Any] = {
    "decided_on": "2026-04-20",
    "decided_by": "arsstamma",
    "paid_on": "2026-04-30",
    "payout_entry_id": ENTRY,
    "recipients": [{"name": "Anna Ek", "amount": 100}],
  }

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", self.URL, json=self.VALID)).status_code == 401

  async def test_refuses_a_body_without_recipients(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert await status(client, "POST", self.URL, {**self.VALID, "recipients": []}) == 400

  async def test_records_the_recipients(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, dividends, "record_ledger_dividend", done({"dividend_id": DIVIDEND, "status": "paid"}, created=True))
    assert await status(client, "POST", self.URL, self.VALID) == 201

  async def test_lists_the_payouts_of_a_year(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    """The GET has no TS test; Number(year) reads what Accounted's did."""
    listed = answers(monkeypatch, dividends, "list_ledger_dividend_payouts", [])
    for bad in ("", "?year=", "?year=26", "?year=2026.5", "?year=2100", "?year=x"):
      assert await status(client, "GET", f"{self.URL}{bad}") == 400
    res = await client.get(self.URL, params={"year": "2026"})
    assert res.json() == {"data": {"payouts": []}}
    assert listed == [(company, 2026)]


class TestKu31:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", KU31)).status_code == 401
    assert (await anonymous(app, "GET", f"{KU31}/file")).status_code == 401

  async def test_refuses_a_malformed_year_and_a_bad_answer(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert await status(client, "GET", f"{BASE}/ku31/26") == 400
    assert await status(client, "PUT", KU31, {"famansforetag": "yes"}) == 400

  async def test_answers_the_status_and_saves_the_answers(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, ku31, "load_ku31_status", {"income_year": 2026, "ready": False, "blockers": []})
    saved = answers(monkeypatch, ku31, "save_ku31_settings", done({}))
    assert await status(client, "GET", KU31) == 200
    assert await status(client, "PUT", KU31, {"famansforetag": True, "contact_name": "Anna Ek"}) == 200
    assert saved[0][0] == 2026

  async def test_downloads_the_file_as_xml_and_refuses_with_the_blockers_when_not_ready(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    generated = done({"filename": "KU31_2026_5560000001.xml", "xml": '<?xml version="1.0"?><Skatteverket/>', "recipients": 1})
    answers(monkeypatch, ku31, "generate_ku31_file", generated, refused("KU31_NOT_READY", "Anna Ek saknar personnummer."))
    res = await client.get(f"{KU31}/file")
    assert res.status_code == 200
    assert "application/xml" in res.headers["content-type"]
    assert "KU31_2026_5560000001.xml" in res.headers["content-disposition"]
    assert res.headers["cache-control"] == "private, no-store"

    res = await client.get(f"{KU31}/file")
    assert res.status_code == 409
    assert error_code(res) == "KU31_NOT_READY"


class TestContributionsAndChanges:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    for url in (f"{BASE}/contributions", f"{BASE}/changes", CHANGE_BOOK):
      assert (await anonymous(app, "POST", url, json={})).status_code == 401

  async def test_refuses_invalid_bodies(self, client: httpx.AsyncClient, company: UUID) -> None:
    split = {"kind": "split", "decided_on": "2026-01-01", "decided_by": "arsstamma", "share_count": 1}
    assert await status(client, "POST", f"{BASE}/contributions", {"promised_on": "2026-01-01", "amount": -5}) == 400
    assert await status(client, "POST", f"{BASE}/changes", split) == 400
    assert await status(client, "POST", CHANGE_BOOK, {"step": "later", "date": "2026-01-01"}) == 400

  async def test_answers_404_for_a_capital_change_not_found(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    booked = answers(monkeypatch, capital_changes, "book_capital_change", refused("CAPITAL_CHANGE_NOT_FOUND"))
    body = {"step": "registration", "date": "2026-01-01"}
    assert await status(client, "POST", f"{BASE}/changes/nope/book", body) == 404
    assert booked == []
    assert await status(client, "POST", CHANGE_BOOK, body) == 404

  async def test_books_a_contribution_with_the_holder_named_and_records_a_nyemission(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    contributed = answers(monkeypatch, contributions, "create_shareholder_contribution", done({"shareholder_contribution_id": "c1"}, created=True))
    body = {"holder_name": "Anna Ek", "promised_on": "2026-03-01", "amount": 50000, "conditional": True}
    assert await status(client, "POST", f"{BASE}/contributions", body) == 201
    given = contributed[0][0]
    assert (given["holder"]["party_id"], given["holder"]["name"]) == (None, "Anna Ek")
    assert (given["amount"], given["conditional"]) == (50000, True)

    answers(monkeypatch, capital_changes, "create_capital_change", done({"capital_change_id": CHANGE, "kind": "nyemission"}, created=True))
    change = {"kind": "nyemission", "decided_on": "2026-09-01", "decided_by": "extra_stamma", "share_count": 100, "price_per_share": 1000}
    assert await status(client, "POST", f"{BASE}/changes", change) == 201

  async def test_refuses_a_registration_before_the_payment(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    """ABL 13:28."""
    answers(monkeypatch, capital_changes, "book_capital_change", refused("CAPITAL_CHANGE_NOT_PAID"))
    assert await status(client, "POST", CHANGE_BOOK, {"step": "registration", "date": "2026-10-01"}) == 409
