"""The dossier's kvittning routes:

- src/app/api/parties/[id]/open-items/__tests__/route.test.ts (3 cases)
- src/app/api/parties/[id]/setoffs/__tests__/route.test.ts (7 cases)

As in the TS suites, the library (api.invoices.counterparty_setoff, invoicing's) is faked: these pin the doors.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.invoices import counterparty_setoff
from api.invoices.counterparty_setoff import BookSetoffInput
from api.models.user import User
from api.settings import settings
from api.tests.parties.conftest import anonymous, as_viewer
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

# The shape of a uuid, but version 9: z.uuid() refuses it.
NOT_RFC_UUID = "11111111-1111-9111-8111-111111111111"

pytestmark = pytest.mark.asyncio

PARTY = str(uuid4())
BODY = {"invoice_id": str(uuid4()), "supplier_invoice_id": str(uuid4())}


@pytest.fixture
def lib(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  state: dict[str, Any] = {"balance": None, "canonical": {PARTY: PARTY}, "outcome": None, "loaded": [], "booked": []}

  async def load(_session: Any, company_id: Any, **ref: Any) -> Any:
    state["loaded"].append((company_id, ref))
    return state["balance"]

  async def canonical(_session: Any, _company_id: Any, _ids: Any) -> Any:
    return state["canonical"]

  async def book(ctx: Any, setoff: BookSetoffInput, *, dry_run: bool) -> Any:
    state["booked"].append(((ctx.company_id, ctx.user_id), setoff, dry_run))
    return state["outcome"]

  monkeypatch.setattr(counterparty_setoff, "load_counterparty_balance", load)
  monkeypatch.setattr(counterparty_setoff, "resolve_canonical_parties", canonical)
  monkeypatch.setattr(counterparty_setoff, "book_counterparty_setoff", book)
  return state


class TestOpenItems:
  async def test_answers_401_without_a_session(self, app: FastAPI, company: UUID, lib: dict[str, Any]) -> None:
    assert (await anonymous(app, "GET", f"/parties/{PARTY}/open-items")).status_code == 401
    assert lib["loaded"] == []

  async def test_answers_404_for_an_id_it_cannot_parse_or_a_party_without_a_balance(
    self, client: httpx.AsyncClient, company: UUID, lib: dict[str, Any]
  ) -> None:
    for bad in ("nope", NOT_RFC_UUID):
      res = await client.get(f"/parties/{bad}/open-items")
      assert (res.status_code, res.json()["error"]["code"]) == (404, "NOT_FOUND")
    assert lib["loaded"] == []
    res = await client.get(f"/parties/{PARTY}/open-items")
    assert (res.status_code, res.json()["error"]["code"]) == (404, "SETOFF_PARTY_NOT_FOUND")

  async def test_answers_the_balance_with_setoff_enabled_following_the_switch(
    self, client: httpx.AsyncClient, company: UUID, lib: dict[str, Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    lib["balance"] = {"party": {"party_id": PARTY}, "receivables": [], "payables": [], "totals": [], "setoffs": []}
    for value, enabled in (("", False), ("true", True)):
      monkeypatch.setattr(settings, "COUNTERPARTY_SETOFF_ENABLED", value)
      res = await client.get(f"/parties/{PARTY}/open-items")
      assert (res.status_code, res.json()) == (200, {"data": {**lib["balance"], "setoff_enabled": enabled}})
      assert res.headers["cache-control"] == "no-store"
    assert lib["loaded"][0] == (company, {"party_id": PARTY})


class TestSetoffs:
  @pytest.fixture(autouse=True)
  def _on(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "COUNTERPARTY_SETOFF_ENABLED", "1")

  async def test_answers_401_without_a_session(self, app: FastAPI, company: UUID, lib: dict[str, Any]) -> None:
    assert (await anonymous(app, "POST", f"/parties/{PARTY}/setoffs", json=BODY)).status_code == 401
    assert lib["booked"] == []

  async def test_answers_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, lib: dict[str, Any]) -> None:
    await as_viewer(session, company, user)
    assert (await client.post(f"/parties/{PARTY}/setoffs", json=BODY)).status_code == 403
    assert lib["booked"] == []

  async def test_answers_503_while_the_switch_is_off(
    self, client: httpx.AsyncClient, company: UUID, lib: dict[str, Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "COUNTERPARTY_SETOFF_ENABLED", "")
    res = await client.post(f"/parties/{PARTY}/setoffs", json=BODY)
    assert (res.status_code, res.json()["error"]["code"]) == (503, "SETOFF_DISABLED")
    assert lib["booked"] == []

  @pytest.mark.parametrize(
    "body", [{"invoice_id": BODY["invoice_id"]}, {**BODY, "amount": -5}, {**BODY, "setoff_date": "30/9/2026"}, {**BODY, "note": "x" * 501}]
  )
  async def test_answers_400_on_a_bad_body(self, client: httpx.AsyncClient, company: UUID, lib: dict[str, Any], body: dict[str, Any]) -> None:
    assert (await client.post(f"/parties/{PARTY}/setoffs", json=body)).status_code == 400
    assert lib["booked"] == []

  async def test_answers_404_for_a_party_id_it_cannot_parse_or_find(self, client: httpx.AsyncClient, company: UUID, lib: dict[str, Any]) -> None:
    for bad in ("not-a-uuid", NOT_RFC_UUID):
      res = await client.post(f"/parties/{bad}/setoffs", json=BODY)
      assert (res.status_code, res.json()["error"]["code"]) == (404, "NOT_FOUND")
    lib["canonical"] = {}
    res = await client.post(f"/parties/{PARTY}/setoffs", json=BODY)
    assert (res.status_code, res.json()["error"]["code"]) == (404, "SETOFF_PARTY_NOT_FOUND")
    assert lib["booked"] == []

  async def test_answers_the_preview_on_a_dry_run_pinned_to_the_canonical_party(
    self, client: httpx.AsyncClient, company: UUID, user: User, lib: dict[str, Any]
  ) -> None:
    lib["canonical"] = {PARTY: "canonical-party"}
    lib["outcome"] = OperationOutcome(ok=True, dry_run=True, preview={"amount": 1388})
    res = await client.post(f"/parties/{PARTY}/setoffs", json={**BODY, "dry_run": True, "amount": 1388.1, "setoff_date": "2026-09-30", "note": " Avtal "})
    assert (res.status_code, res.json()) == (200, {"data": {"amount": 1388}})
    [(ctx, booked, dry_run)] = lib["booked"]
    assert (ctx, dry_run) == ((company, user.id), True)
    assert booked == BookSetoffInput(
      invoice_id=BODY["invoice_id"],
      supplier_invoice_id=BODY["supplier_invoice_id"],
      amount=Decimal("1388.1"),
      setoff_date="2026-09-30",
      note="Avtal",
      expected_party_id="canonical-party",
    )
    assert isinstance(booked.amount, Decimal)

  async def test_books_the_setoff_and_answers_201_with_any_warning(self, client: httpx.AsyncClient, company: UUID, lib: dict[str, Any]) -> None:
    warning = {"code": "SETOFF_UNDERLAG_NOT_ARCHIVED", "message_sv": "x", "message_en": "y"}
    lib["outcome"] = OperationOutcome(ok=True, data={"setoff_id": "s-1", "journal_entry_id": "je-1"}, warnings=[warning])
    res = await client.post(f"/parties/{PARTY}/setoffs", json=BODY)
    assert (res.status_code, res.json()) == (201, {"data": {"setoff_id": "s-1", "journal_entry_id": "je-1"}, "warnings": [warning]})
    [(_, booked, dry_run)] = lib["booked"]
    assert (booked.amount, booked.setoff_date, booked.note, dry_run) == (None, None, None, False)

  @pytest.mark.parametrize(("code", "status"), [("SETOFF_PARTY_MISMATCH", 422), ("SETOFF_INVOICE_NOT_FOUND", 404)])
  async def test_answers_a_refusal_with_its_registered_code_and_status(
    self, client: httpx.AsyncClient, company: UUID, lib: dict[str, Any], code: str, status: int
  ) -> None:
    lib["outcome"] = OperationOutcome(ok=False, code=code)
    res = await client.post(f"/parties/{PARTY}/setoffs", json=BODY)
    assert (res.status_code, res.json()["error"]["code"]) == (status, code)
