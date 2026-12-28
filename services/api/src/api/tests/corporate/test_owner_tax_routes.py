"""Port of src/app/api/bolaget/owner-tax/__tests__/routes.test.ts (27): the K10 underlag, the owner loans and KU20."""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.corporate import http as corporate_http
from api.corporate.owner_tax import k10, ku20, loans, loans_view, pdf
from api.models.user import User
from api.tests.bookkeeping.conftest import anonymous, answers, error_code, insert_period
from api.tests.corporate.conftest import done, outside_the_rollout, preview, refused, status
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BASE = "/bolaget/owner-tax"
LOAN = "22222222-2222-4222-8222-222222222222"
ANNA = "33333333-3333-4333-8333-333333333333"
OWNER = f"{BASE}/k10/2026/owners/{ANNA}"
ONE_LOAN = f"{BASE}/loans/{LOAN}"
K10_VIEW: dict[str, Any] = {"income_year": 2026, "supported": True, "owners": [{"party_id": ANNA, "name": "Anna Ek", "result": {"lines": []}}]}


@pytest.fixture(autouse=True)
def rendered(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
  """The PDF renderers and the pure special list, replaced as the TS replaced them."""
  calls: list[tuple[str, Any]] = []

  def renderer(name: str, content: bytes) -> None:
    async def render(data: Any) -> bytes:
      calls.append((name, data))
      return content

    monkeypatch.setattr(pdf, name, render)

  renderer("render_k10_underlag_pdf", b"%PDF-k10")
  renderer("render_special_list_pdf", b"%PDF-list")
  monkeypatch.setattr(loans_view, "special_list", lambda _view, _year: [])
  return calls


class Page:
  """What the page reads, answered; the calls recorded."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.k10 = answers(monkeypatch, k10, "load_k10_year", K10_VIEW)
    self.ku20 = answers(monkeypatch, ku20, "load_ku20_status", {"income_year": 2026, "recipients": [], "blockers": [], "ready": False})
    self.note = answers(monkeypatch, loans_view, "load_board_loans_note", {"balance_date": "2026-12-31", "applicable": False})
    answers(monkeypatch, loans_view, "load_owner_loans_view", {"as_of": "2026-10-29", "loans": [], "reconciliation": [], "flagged": 0})


class TestPage:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    loaded = answers(monkeypatch, k10, "load_k10_year")
    assert (await anonymous(app, "GET", BASE)).status_code == 401
    assert loaded == []

  async def test_answers_404_outside_the_rollout(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    outside_the_rollout(monkeypatch)
    assert await status(client, "GET", BASE) == 404

  async def test_refuses_a_malformed_year(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert await status(client, "GET", f"{BASE}?year=20x6") == 400

  async def test_answers_everything_the_page_shows(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    page = Page(monkeypatch)
    res = await client.get(BASE, params={"year": "2026"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["year"], data["k10"]["income_year"], data["special_list"], data["can_download_ku20"]) == (2026, 2026, [], True)
    assert page.k10 == [(2026,)]
    assert page.note == [("2026-12-31",)]

  async def test_reads_the_note_on_the_balance_day_of_a_broken_year(
    self, client: httpx.AsyncClient, company: UUID, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_period(session, company, user.id, "2025-07-01", "2026-06-30")
    page = Page(monkeypatch)
    assert await status(client, "GET", f"{BASE}?year=2026") == 200
    assert page.note == [("2026-06-30",)]

  async def test_without_a_year_reads_the_year_the_page_opens_on_last_year_in_january(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(corporate_http, "today_iso_stockholm", lambda: "2027-01-15")
    page = Page(monkeypatch)
    res = await client.get(BASE)
    assert res.status_code == 200
    assert res.json()["data"]["year"] == 2026
    assert page.k10 == [(2026,)]
    assert page.ku20 == [(2026,)]


class TestK10Inputs:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "PUT", OWNER, json={"saved_dividend_space": 1})).status_code == 401

  async def test_refuses_a_bad_party_id_a_negative_figure_or_an_unknown_field(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    saved = answers(monkeypatch, k10, "save_k10_inputs")
    assert await status(client, "PUT", f"{BASE}/k10/2026/owners/nope", {"saved_dividend_space": 1}) == 400
    assert await status(client, "PUT", OWNER, {"saved_dividend_space": -5}) == 400
    assert await status(client, "PUT", OWNER, {"personnummer": "19121212-1212"}) == 400
    assert saved == []

  async def test_answers_404_for_someone_who_is_no_owner_that_year(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, k10, "save_k10_inputs", refused("K10_OWNER_NOT_FOUND"))
    res = await client.put(OWNER, json={"saved_dividend_space": 1000})
    assert res.status_code == 404
    assert error_code(res) == "K10_OWNER_NOT_FOUND"

  async def test_previews_and_saves_the_owners_figures_with_the_path_ids(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    saved = answers(monkeypatch, k10, "save_k10_inputs", preview({"income_year": 2026}), done({"party_id": ANNA, "income_year": 2026}))
    assert await status(client, "PUT", f"{OWNER}?dry_run=true", {"saved_dividend_space": 120000}) == 200
    assert saved[0] == ({"party_id": ANNA, "income_year": 2026, "saved_dividend_space": 120000}, {"dry_run": True})
    assert await status(client, "PUT", OWNER, {"saved_dividend_space": 120000}) == 200
    assert saved[1][-1] == {"dry_run": False}


class TestK10Pdf:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", f"{OWNER}/pdf")).status_code == 401

  async def test_answers_404_for_a_party_that_is_no_owner(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, k10, "load_k10_year", {**K10_VIEW, "owners": []})
    assert await status(client, "GET", f"{OWNER}/pdf") == 404

  async def test_renders_the_owners_underlag_as_a_pdf(
    self, client: httpx.AsyncClient, company: UUID, rendered: list[tuple[str, Any]], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    answers(monkeypatch, k10, "load_k10_year", K10_VIEW)
    res = await client.get(f"{OWNER}/pdf")
    assert res.status_code == 200
    assert res.headers["content-type"] == "application/pdf"
    assert 'filename="K10-underlag_2026_Anna_Ek.pdf"' in res.headers["content-disposition"]
    ((name, data),) = rendered
    assert name == "render_k10_underlag_pdf"
    assert data["owner"]["party_id"] == ANNA
    assert data["company"]["name"] == "Acme AB"


class TestLoans:
  URL = f"{BASE}/loans"
  VALID = {"party_id": ANNA, "direction": "borrows", "principal": 200000, "start_date": "2026-03-01"}

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", self.URL, json=self.VALID)).status_code == 401

  async def test_refuses_a_bad_direction_an_account_outside_the_owner_loan_groups_or_an_unknown_field(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    created = answers(monkeypatch, loans, "create_owner_loan")
    for extra in ({"direction": "sideways"}, {"account": "1930"}, {"personnummer": "1"}):
      assert await status(client, "POST", self.URL, {**self.VALID, **extra}) == 400
    assert created == []

  async def test_previews_and_registers_carrying_the_warnings(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    warning = {"code": "LOAN_BAN_PROHIBITED", "message_sv": "s", "message_en": "e"}
    registered = done({"owner_loan_id": LOAN, "loan_ban": {"status": "prohibited"}}, created=True, warnings=[warning])
    created = answers(monkeypatch, loans, "create_owner_loan", preview({"loan_ban": {"status": "not_applicable"}}), registered)
    assert await status(client, "POST", f"{self.URL}?dry_run=true", self.VALID) == 200
    assert (created[0][0]["party"]["party_id"], created[0][0]["direction"]) == (ANNA, "borrows")
    res = await client.post(self.URL, json={**self.VALID, "direction": "lends"})
    assert res.status_code == 201
    assert res.json()["warnings"] == [warning]


class TestLoanUpdate:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "PATCH", ONE_LOAN, json={"outstanding": 1})).status_code == 401

  async def test_refuses_a_bad_id_or_status(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert await status(client, "PATCH", f"{BASE}/loans/nope", {"outstanding": 1}) == 400
    assert await status(client, "PATCH", ONE_LOAN, {"status": "forgiven"}) == 400

  async def test_answers_404_for_a_loan_that_is_not_in_the_register(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, loans, "update_owner_loan", refused("OWNER_LOAN_NOT_FOUND"))
    assert await status(client, "PATCH", ONE_LOAN, {"outstanding": 1}) == 404

  async def test_marks_a_loan_repaid(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    updated = answers(monkeypatch, loans, "update_owner_loan", done({"owner_loan_id": LOAN, "status": "repaid", "outstanding": 0}))
    assert await status(client, "PATCH", ONE_LOAN, {"status": "repaid", "repaid_on": "2026-11-30"}) == 200
    assert updated[0][0] == {"owner_loan_id": LOAN, "status": "repaid", "repaid_on": "2026-11-30"}


class TestLoanInterest:
  URL = f"{ONE_LOAN}/interest"
  VALID = {"income_year": 2026, "interest_amount": 8000, "tax_withheld": 2400}

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", self.URL, json=self.VALID)).status_code == 401

  async def test_refuses_a_missing_amount(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert await status(client, "POST", self.URL, {"income_year": 2026}) == 400

  async def test_answers_404_for_an_unknown_loan_and_saves_a_known_one(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, loans, "set_loan_interest", refused("OWNER_LOAN_NOT_FOUND"), done({**self.VALID, "owner_loan_id": LOAN}))
    assert await status(client, "POST", self.URL, self.VALID) == 404
    assert await status(client, "POST", self.URL, self.VALID) == 200


class TestSpecialList:
  URL = f"{BASE}/special-list/2026"

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", self.URL)).status_code == 401

  async def test_refuses_a_malformed_year_and_prints_the_list_as_a_pdf(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, loans_view, "load_owner_loans_view", {"as_of": "2026-10-29", "loans": [], "reconciliation": [], "flagged": 0})
    assert await status(client, "GET", f"{BASE}/special-list/26") == 400
    res = await client.get(self.URL)
    assert res.status_code == 200
    assert res.headers["content-type"] == "application/pdf"


class TestKu20File:
  URL = f"{BASE}/ku20/2026/file"

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", self.URL)).status_code == 401

  async def test_maps_a_refusal_to_its_code(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    """Not ready, or not an owner or admin."""
    answers(monkeypatch, ku20, "generate_ku20_file", refused("KU20_NOT_READY", "Ange kontaktperson."))
    res = await client.get(self.URL)
    assert res.status_code == 409
    assert error_code(res) == "KU20_NOT_READY"

  async def test_downloads_the_xml(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, ku20, "generate_ku20_file", done({"filename": "KU20_2026_5560000000.xml", "xml": "<Skatteverket/>", "recipients": 1}))
    res = await client.get(self.URL)
    assert res.status_code == 200
    assert "application/xml" in res.headers["content-type"]
    assert res.text == "<Skatteverket/>"
