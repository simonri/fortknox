"""Port of src/app/api/commitments/__tests__/routes.test.ts (19): the doors of Avtal och åtaganden. The rules live in the
services; here a session, a writing role, the body, the failures the services answer and what reaches them."""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.corporate.commitments import agreements, group_links, securities
from api.tests.bookkeeping.conftest import anonymous, answers, error_code
from api.tests.corporate.conftest import done, refused, status
from fastapi import FastAPI

pytestmark = pytest.mark.asyncio

BASE = "/commitments"
VIEW = {"agreement_id": "agr-1", "title": "Hyresavtal kontor", "status": "active"}


class TestOverview:
  async def test_returns_401_without_a_session(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    listed = answers(monkeypatch, agreements, "list_agreements")
    assert (await anonymous(app, "GET", BASE)).status_code == 401
    assert listed == []

  async def test_answers_404_outside_the_rollout(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    for module, name in (
      (agreements, "list_agreements"),
      (agreements, "list_obligations"),
      (securities, "list_securities"),
      (group_links, "list_group_links"),
    ):
      answers(monkeypatch, module, name, refused("COMMITMENTS_UNAVAILABLE"))
    res = await client.get(BASE)
    assert res.status_code == 404
    assert error_code(res) == "COMMITMENTS_UNAVAILABLE"

  async def test_gathers_the_agreements_the_payments_due_or_missed_the_securities_and_the_group(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    obligations = [
      {"obligation_id": "o-1", "status": "missed", "due_on": "2000-01-01"},
      {"obligation_id": "o-2", "status": "matched", "due_on": "2000-01-02"},
      {"obligation_id": "o-3", "status": "expected", "due_on": "2999-01-01"},
      {"obligation_id": "o-4", "status": "expected", "due_on": "2000-01-03"},
    ]
    listed = answers(monkeypatch, agreements, "list_agreements", done({"agreements": [VIEW]}))
    answers(monkeypatch, agreements, "list_obligations", done({"obligations": obligations}))
    texts = {"securities_pledged": None, "contingent_liabilities": None}
    answers(monkeypatch, securities, "list_securities", done({"securities": [], "balance_date": "2026-10-29", "note_texts": texts}))
    answers(monkeypatch, group_links, "list_group_links", done({"group_links": [], "applies": True}))
    res = await client.get(BASE)
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["agreements"] == [VIEW]
    assert [row["obligation_id"] for row in data["upcoming_payments"]] == ["o-1", "o-3"]
    assert data["group_structure_applies"] is True
    assert listed == [({}, data["today"])]


class TestCreateAgreement:
  URL = f"{BASE}/agreements"
  BODY = {"kind": "rental", "title": "Hyresavtal kontor", "amount": 12500, "period": "monthly", "starts_on": "2026-01-01"}

  async def test_returns_401_without_a_session(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    created = answers(monkeypatch, agreements, "create_agreement")
    assert (await anonymous(app, "POST", self.URL, json=self.BODY)).status_code == 401
    assert created == []

  async def test_returns_403_for_a_member_without_a_writing_role(
    self, client: httpx.AsyncClient, viewer_company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    created = answers(monkeypatch, agreements, "create_agreement")
    assert await status(client, "POST", self.URL, self.BODY) == 403
    assert created == []

  async def test_returns_400_for_an_unknown_kind_an_amount_without_a_period_an_end_before_the_start_or_an_unknown_field(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    created = answers(monkeypatch, agreements, "create_agreement")
    without_period = {key: value for key, value in self.BODY.items() if key != "period"}
    for bad in ({**self.BODY, "kind": "marriage"}, without_period, {**self.BODY, "ends_on": "2025-01-01"}, {**self.BODY, "source_document_id": "x"}):
      assert await status(client, "POST", self.URL, bad) == 400
    assert created == []

  async def test_registers_the_agreement_and_answers_201(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    created = answers(monkeypatch, agreements, "create_agreement", done(VIEW, created=True))
    res = await client.post(self.URL, json=self.BODY)
    assert res.status_code == 201
    assert res.json()["data"] == VIEW
    assert created == [(self.BODY, {"dry_run": False})]


class TestChangeAgreement:
  URL = f"{BASE}/agreements/agr-1"

  async def test_returns_401_without_a_session(self, app: FastAPI) -> None:
    assert (await anonymous(app, "PATCH", self.URL, json={"amount": 1})).status_code == 401
    assert (await anonymous(app, "POST", f"{self.URL}/end", json={})).status_code == 401

  async def test_returns_400_for_a_bad_date(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert await status(client, "POST", f"{self.URL}/end", {"ended_on": "31/10/2026"}) == 400

  async def test_answers_404_for_an_agreement_the_company_does_not_have_and_409_for_a_derived_one(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    answers(monkeypatch, agreements, "update_agreement", refused("AGREEMENT_NOT_FOUND"))
    answers(monkeypatch, agreements, "end_agreement", refused("AGREEMENT_DERIVED"))
    assert await status(client, "PATCH", f"{BASE}/agreements/nope", {"amount": 1, "period": "monthly"}) == 404
    res = await client.post(f"{self.URL}/end", json={})
    assert res.status_code == 409
    assert error_code(res) == "AGREEMENT_DERIVED"

  async def test_passes_the_id_and_the_changes_on(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    updated = answers(monkeypatch, agreements, "update_agreement", done(VIEW))
    ended = answers(monkeypatch, agreements, "end_agreement", done({**VIEW, "status": "ended"}))
    assert await status(client, "PATCH", self.URL, {"notice_months": 3}) == 200
    assert updated == [("agr-1", {"notice_months": 3}, {"dry_run": False})]
    assert await status(client, "POST", f"{self.URL}/end", {"ended_on": "2026-10-31"}) == 200
    assert ended == [("agr-1", {"ended_on": "2026-10-31"}, {"dry_run": False})]


class TestSecurities:
  URL = f"{BASE}/securities"
  BODY: dict[str, Any] = {"kind": "foretagsinteckning", "description": "Företagsinteckning för checkkredit", "amount": 500000}

  async def test_returns_401_without_a_session(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", self.URL, json=self.BODY)).status_code == 401

  async def test_returns_400_for_an_unknown_kind_a_negative_amount_or_a_release_before_the_start(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    created = answers(monkeypatch, securities, "create_security")
    assert await status(client, "POST", self.URL, {**self.BODY, "kind": "pant"}) == 400
    assert await status(client, "POST", self.URL, {**self.BODY, "amount": -1}) == 400
    assert await status(client, "PATCH", f"{self.URL}/s-1", {"valid_from": "2026-02-01", "valid_to": "2026-01-01"}) == 400
    assert created == []

  async def test_answers_404_for_a_security_the_company_does_not_have(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, securities, "update_security", refused("SECURITY_NOT_FOUND"))
    assert await status(client, "PATCH", f"{self.URL}/nope", {"amount": 1}) == 404

  async def test_registers_a_security_and_answers_201(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, securities, "create_security", done({"security_id": "s-1"}, created=True))
    res = await client.post(self.URL, json=self.BODY)
    assert res.status_code == 201
    assert res.json()["data"]["security_id"] == "s-1"


class TestGroupLinks:
  URL = f"{BASE}/group-links"
  BODY = {"relation": "parent", "counterparty_name": "Ägarbolaget AB", "ownership_percent": 100}

  async def test_returns_401_without_a_session(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", self.URL, json=self.BODY)).status_code == 401

  async def test_returns_400_for_a_percent_above_100_or_an_account_outside_13xx(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    created = answers(monkeypatch, group_links, "create_group_link")
    assert await status(client, "POST", self.URL, {**self.BODY, "ownership_percent": 120}) == 400
    assert await status(client, "POST", self.URL, {**self.BODY, "bas_account": "1930"}) == 400
    assert created == []

  async def test_answers_404_for_a_link_the_company_does_not_have_and_409_for_an_enskild_firma(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    answers(monkeypatch, group_links, "update_group_link", refused("GROUP_LINK_NOT_FOUND"))
    answers(monkeypatch, group_links, "create_group_link", refused("GROUP_LINKS_NOT_FOR_LEGAL_FORM"))
    assert await status(client, "PATCH", f"{self.URL}/nope", {"voting_percent": 50}) == 404
    assert await status(client, "POST", self.URL, self.BODY) == 409

  async def test_registers_a_parent_and_answers_201(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    created = answers(monkeypatch, group_links, "create_group_link", done({"group_link_id": "g-1"}, created=True))
    assert await status(client, "POST", self.URL, self.BODY) == 201
    assert (created[0][0]["relation"], created[0][0]["ownership_percent"]) == ("parent", 100)
    assert created[0][-1] == {"dry_run": False}
