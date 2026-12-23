"""Port of src/app/api/bookkeeping/proposal-preview/__tests__/route.test.ts. The preview itself is bookkeeping.api.15's
and stubbed here; the TS mocked the same function."""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.bookkeeping import proposal_preview
from api.tests.bookkeeping.conftest import anonymous, answers, error_code
from fastapi import FastAPI

pytestmark = pytest.mark.asyncio

PATH = "/bookkeeping/proposal-preview"
TX_ID = "6f1c2b8e-1d2a-4c3b-9e8f-7a6b5c4d3e2f"


async def test_401_when_not_authenticated(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
  calls = answers(monkeypatch, proposal_preview, "preview_proposal_lines")
  assert (await anonymous(app, "POST", PATH, json={"amount": 100, "template_id": "saas"})).status_code == 401
  assert calls == []


async def test_400_for_a_body_that_names_neither_a_transaction_nor_a_total(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  calls = answers(monkeypatch, proposal_preview, "preview_proposal_lines")
  bodies: list[dict[str, Any]] = [
    {"amount": 100},
    {"transaction_id": "not-a-uuid", "booking": {"is_business": True}},
    {"amount": -5, "template_id": "saas"},
  ]
  for body in bodies:
    assert (await client.post(PATH, json=body)).status_code == 400
  assert calls == []


async def test_404_when_the_transaction_is_not_the_companys(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  answers(monkeypatch, proposal_preview, "preview_proposal_lines", {"ok": False, "code": "TX_CATEGORIZE_TX_NOT_FOUND"})
  res = await client.post(PATH, json={"transaction_id": TX_ID, "booking": {"is_business": True, "category": "expense_office"}})
  assert (res.status_code, error_code(res)) == (404, "TX_CATEGORIZE_TX_NOT_FOUND")


async def test_answers_the_refusal_the_booking_would_give_with_its_details(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  refusal: dict[str, Any] = {"ok": False, "code": "TX_CATEGORIZE_INVALID_TEMPLATE", "details": {"templateId": "ab_only", "reason": "not_for_entity"}}
  answers(
    monkeypatch, proposal_preview, "preview_proposal_lines", refusal, {**refusal, "message": {"sv": "Nej"}}, {**refusal, "message": {"sv": "Nej", "en": "No"}}
  )
  plain, only_swedish, both = [(await client.post(PATH, json={"amount": 125, "template_id": "ab_only"})) for _ in range(3)]
  assert (plain.status_code, error_code(plain)) == (400, "TX_CATEGORIZE_INVALID_TEMPLATE")
  assert plain.json()["error"]["details"] == refusal["details"]
  # Added in the port: the refusal's own message in both locales or neither.
  assert only_swedish.json()["error"]["message"] == plain.json()["error"]["message"] != "Nej"
  assert (both.json()["error"]["message"], both.json()["error"]["message_en"]) == ("Nej", "No")


async def test_answers_the_lines_for_the_active_company_the_parsed_proposal_passed_as_sent(
  client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
  lines = [
    {"side": "debet", "account": "6540", "amount": 100},
    {"side": "debet", "account": "2641", "amount": 25},
    {"side": "kredit", "account": "1930", "amount": 125, "settlement": True},
  ]
  calls = answers(monkeypatch, proposal_preview, "preview_proposal_lines", {"ok": True, "lines": lines})
  body = {"transaction_id": TX_ID, "booking": {"is_business": True, "category": "expense_software", "vat_treatment": "standard_25"}}
  res = await client.post(PATH, json=body)
  assert res.status_code == 200
  assert res.json() == {"data": {"lines": lines}}
  assert [(c[0], c[2]) for c in calls] == [(company, body)]


async def test_takes_an_utlagg_pair_as_money_out_with_its_reverse_charge_supplier_type(
  client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
  calls = answers(monkeypatch, proposal_preview, "preview_proposal_lines", {"ok": True, "lines": []})
  pair = {"debit_account": "5420", "credit_account": "2820", "vat_treatment": "reverse_charge", "reverse_charge_supplier_type": "non_eu_business"}
  assert (await client.post(PATH, json={"amount": 1000, "pair": pair})).status_code == 200
  assert calls[0][2] == {"amount": 1000, "pair": pair}


async def test_a_viewer_may_ask(client: httpx.AsyncClient, viewer_company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  """Added in the port: a POST only because the proposal travels as a body, so no write permission."""
  answers(monkeypatch, proposal_preview, "preview_proposal_lines", {"ok": True, "lines": []})
  assert (await client.post(PATH, json={"amount": 100, "template_id": "saas"})).status_code == 200
