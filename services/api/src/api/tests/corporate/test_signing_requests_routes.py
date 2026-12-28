"""Ports of src/app/api/signing-requests/__tests__/routes.test.ts (16) and signing/availability/__tests__/route.test.ts (3): the
session doors of BankID document signing. The rules live in api.signing.requests and are tested there (corporate.api.07);
here a session, the body, the not-found answer and what reaches the service."""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.models.user import User
from api.signing import requests, seal
from api.tests.bookkeeping.conftest import anonymous, error_code
from api.tests.corporate.conftest import done, refused
from fastapi import FastAPI

pytestmark = pytest.mark.asyncio

DOC = "11111111-1111-4111-8111-111111111111"
REQ = "22222222-2222-4222-8222-222222222222"
SIGNER = "33333333-3333-4333-8333-333333333333"
MEMBER = "44444444-4444-4444-8444-444444444444"
VALID: dict[str, Any] = {
  "document_id": DOC,
  "title": "Hyresavtal",
  "message": "Hej",
  "expires_in_days": 30,
  "send_email": True,
  "signers": [
    {"name": "Anna Andersson", "email": "anna@example.se", "role_label": "VD", "personal_number": "199001011239"},
    {"name": "Erik Eriksson", "user_id": MEMBER},
  ],
}


def view(**overrides: Any) -> dict[str, Any]:
  return {
    "signing_request_id": REQ,
    "title": "Hyresavtal",
    "state": "open",
    "completed_at": None,
    "signed_document_id": None,
    "evidence_document_id": None,
    "signers": [],
    **overrides,
  }


class Service:
  """The functions behind the routes: `answers` per function (a list is answered in turn), `calls` what reached them."""

  def __init__(self) -> None:
    self.calls: list[tuple[str, Any, tuple[Any, ...], dict[str, Any]]] = []
    self.answers: dict[str, Any] = {
      "create_signing_request": done({"signing_request_id": REQ, "status": "open", "signers": []}, created=True),
      "list_signing_requests": [view()],
      "get_signing_request": done(view()),
      "cancel_signing_request": done({"signing_request_id": REQ, "cancelled": True}),
      "remind_signer": done({"signing_request_id": REQ, "signer_id": SIGNER, "email_sent": True, "url": None}),
      "signing_availability": {"offered": True, "available": True, "arsredovisning": False},
      "ensure_sealed": None,
    }
    self.reread: OperationOutcome | None = None

  def fake(self, name: str) -> Any:
    async def call(ctx: Any, *args: Any, **kwargs: Any) -> Any:
      again = any(called == name for called, *_ in self.calls)
      self.calls.append((name, ctx, args, kwargs))
      return self.reread if again and self.reread is not None else self.answers[name]

    return call

  def only(self) -> tuple[str, Any, tuple[Any, ...], dict[str, Any]]:
    (call,) = self.calls
    return call


@pytest.fixture(autouse=True)
def service(monkeypatch: pytest.MonkeyPatch) -> Service:
  fake = Service()
  for name in fake.answers:
    monkeypatch.setattr(seal if name == "ensure_sealed" else requests, name, fake.fake(name))
  return fake


@pytest.mark.parametrize(
  ("method", "path"),
  [
    ("GET", "/signing-requests"),
    ("POST", "/signing-requests"),
    ("GET", f"/signing-requests/{REQ}"),
    ("POST", f"/signing-requests/{REQ}/cancel"),
    ("POST", f"/signing-requests/{REQ}/signers/{SIGNER}/remind"),
    ("GET", "/signing/availability"),
  ],
)
async def test_answers_401_without_a_session(app: FastAPI, client: httpx.AsyncClient, service: Service, method: str, path: str) -> None:
  assert (await anonymous(app, method, path, **({"json": VALID} if method == "POST" else {}))).status_code == 401
  assert service.calls == []


class TestCreate:
  @pytest.mark.parametrize(
    "body",
    [
      {},
      {**VALID, "document_id": "not-a-uuid"},
      {**VALID, "title": "   "},
      {**VALID, "title": "x" * 201},
      {**VALID, "message": "x" * 1001},
      {**VALID, "expires_in_days": 0},
      {**VALID, "expires_in_days": 91},
      {**VALID, "expires_in_days": 1.5},
      {**VALID, "signers": []},
      {**VALID, "signers": [{"name": f"Person {i}"} for i in range(6)]},
      {**VALID, "signers": [{"name": ""}]},
      {**VALID, "signers": [{"name": "Anna", "email": "not-an-email"}]},
      {**VALID, "signers": [{"name": "Anna", "user_id": "not-a-uuid"}]},
      {**VALID, "signers": [{"name": "Anna", "personal_number": "1" * 21}]},
      {**VALID, "signers": [{"name": "Anna", "annual_report_signature_id": DOC}]},
      {**VALID, "annual_report_version_id": DOC},
      {**VALID, "created_via": "mcp"},
      {**VALID, "send_email": None},
    ],
  )
  async def test_validates_the_document_the_title_the_expiry_and_every_signer(
    self, client: httpx.AsyncClient, company: UUID, service: Service, body: dict[str, Any]
  ) -> None:
    assert (await client.post("/signing-requests", json=body)).status_code == 400
    assert service.calls == []

  async def test_sends_the_document_for_signing_as_the_person_signed_in_through_the_app_door(
    self, client: httpx.AsyncClient, user: User, company: UUID, service: Service
  ) -> None:
    res = await client.post("/signing-requests", json={**VALID, "title": " Hyresavtal "})
    assert (res.status_code, res.json()["data"]["signing_request_id"]) == (201, REQ)
    name, ctx, (input_,), _ = service.only()
    assert (name, ctx.company_id, ctx.user_id) == ("create_signing_request", company, user.id)
    nobody = {"email": None, "role_label": None, "user_id": None, "personal_number": None, "annual_report_signature_id": None}
    assert input_ == {
      "document_id": DOC,
      "title": "Hyresavtal",
      "message": "Hej",
      "expires_in_days": 30,
      "send_email": True,
      "created_via": "app",
      "annual_report_version_id": None,
      "signers": [
        {**nobody, "name": "Anna Andersson", "email": "anna@example.se", "role_label": "VD", "personal_number": "199001011239"},
        {**nobody, "name": "Erik Eriksson", "user_id": MEMBER},
      ],
    }

  async def test_needs_write_access_to_the_company(self, client: httpx.AsyncClient, viewer_company: UUID, service: Service) -> None:
    for path, body in (("", VALID), (f"/{REQ}/cancel", None), (f"/{REQ}/signers/{SIGNER}/remind", None)):
      assert (await client.post(f"/signing-requests{path}", json=body)).status_code == 403
    assert service.calls == []

  @pytest.mark.parametrize(
    ("code", "http"),
    [("SIGNING_UNAVAILABLE", 403), ("SIGNING_SIGNERS_INVALID", 400), ("SIGNING_DOCUMENT_UNSUPPORTED", 422), ("SIGNING_DOCUMENT_CHANGED", 409)],
  )
  async def test_answers_a_refusal_of_the_rules_in_its_envelope(self, client: httpx.AsyncClient, company: UUID, service: Service, code: str, http: int) -> None:
    service.answers["create_signing_request"] = refused(code)
    res = await client.post("/signing-requests", json=VALID)
    assert (res.status_code, error_code(res)) == (http, code)


class TestList:
  async def test_lists_the_active_companys_requests_by_document_and_status_when_asked(self, client: httpx.AsyncClient, company: UUID, service: Service) -> None:
    res = await client.get("/signing-requests", params={"document_id": DOC, "status": "completed"})
    assert (res.status_code, res.json()["data"]) == (200, [view()])
    _, ctx, _, filters = service.only()
    assert (ctx.company_id, filters) == (company, {"document_id": DOC, "status": "completed"})

  async def test_lists_the_boards_requests_on_one_arsredovisning_version(self, client: httpx.AsyncClient, company: UUID, service: Service) -> None:
    version = str(uuid4())
    await client.get("/signing-requests", params={"annual_report_version_id": version})
    assert service.only()[3] == {"annual_report_version_id": version}

  async def test_ignores_a_filter_that_does_not_parse_instead_of_failing(self, client: httpx.AsyncClient, company: UUID, service: Service) -> None:
    assert (await client.get("/signing-requests", params={"document_id": "x", "status": "whatever"})).status_code == 200
    assert service.only()[3] == {}


class TestGet:
  async def test_answers_404_for_a_malformed_id_without_asking_the_service_and_for_an_unknown_request(
    self, client: httpx.AsyncClient, company: UUID, service: Service
  ) -> None:
    res = await client.get("/signing-requests/x")
    assert (res.status_code, error_code(res), service.calls) == (404, "SIGNING_REQUEST_NOT_FOUND", [])
    service.answers["get_signing_request"] = refused("SIGNING_REQUEST_NOT_FOUND")
    assert (await client.get(f"/signing-requests/{REQ}")).status_code == 404

  async def test_answers_the_request_of_the_active_company(self, client: httpx.AsyncClient, company: UUID, service: Service) -> None:
    res = await client.get(f"/signing-requests/{REQ}")
    assert (res.status_code, res.json()["data"]["signing_request_id"]) == (200, REQ)
    name, ctx, args, _ = service.only()
    assert (name, ctx.company_id, args) == ("get_signing_request", company, (REQ,))

  async def test_seals_again_a_completed_request_without_its_copies_and_answers_it_read_again(
    self, client: httpx.AsyncClient, company: UUID, service: Service
  ) -> None:
    completed = {"state": "completed", "completed_at": "2026-10-25T09:00:00+00:00"}
    service.answers["get_signing_request"] = done(view(**completed))
    service.reread = done(view(**completed, signed_document_id="signed", evidence_document_id="evidence"))
    res = await client.get(f"/signing-requests/{REQ}")
    assert (res.status_code, res.json()["data"]["signed_document_id"]) == (200, "signed")
    assert [name for name, *_ in service.calls] == ["get_signing_request", "ensure_sealed", "get_signing_request"]
    unsealed = {"id": REQ, "status": "completed", "completed_at": completed["completed_at"], "signed_document_id": None, "evidence_document_id": None}
    assert service.calls[1][2][0] == unsealed


class TestCancel:
  async def test_answers_404_for_a_malformed_id_without_asking_the_service_and_for_an_unknown_request(
    self, client: httpx.AsyncClient, company: UUID, service: Service
  ) -> None:
    res = await client.post("/signing-requests/x/cancel")
    assert (res.status_code, error_code(res), service.calls) == (404, "SIGNING_REQUEST_NOT_FOUND", [])
    service.answers["cancel_signing_request"] = refused("SIGNING_REQUEST_NOT_FOUND")
    assert (await client.post(f"/signing-requests/{REQ}/cancel")).status_code == 404

  async def test_cancels_as_the_person_signed_in(self, client: httpx.AsyncClient, user: User, company: UUID, service: Service) -> None:
    res = await client.post(f"/signing-requests/{REQ}/cancel")
    assert (res.status_code, res.json()["data"]["cancelled"]) == (200, True)
    _, ctx, args, _ = service.only()
    assert (ctx.company_id, ctx.user_id, args) == (company, user.id, (REQ,))

  async def test_answers_the_refusals_in_their_envelope(self, client: httpx.AsyncClient, company: UUID, service: Service) -> None:
    service.answers["cancel_signing_request"] = refused("FORBIDDEN", "Bara den som skickade signeringen ...")
    assert (await client.post(f"/signing-requests/{REQ}/cancel")).status_code == 403
    service.answers["cancel_signing_request"] = refused("SIGNING_REQUEST_CLOSED")
    assert (await client.post(f"/signing-requests/{REQ}/cancel")).status_code == 409


class TestRemind:
  async def test_answers_404_for_a_malformed_request_or_signer_id_without_asking_the_service(
    self, client: httpx.AsyncClient, company: UUID, service: Service
  ) -> None:
    for request_id, signer_id in (("x", SIGNER), (REQ, "x")):
      res = await client.post(f"/signing-requests/{request_id}/signers/{signer_id}/remind")
      assert (res.status_code, error_code(res)) == (404, "SIGNING_SIGNER_NOT_FOUND")
    assert service.calls == []
    service.answers["remind_signer"] = refused("SIGNING_SIGNER_NOT_FOUND")
    assert (await client.post(f"/signing-requests/{REQ}/signers/{SIGNER}/remind")).status_code == 404

  async def test_reminds_as_the_person_signed_in(self, client: httpx.AsyncClient, user: User, company: UUID, service: Service) -> None:
    res = await client.post(f"/signing-requests/{REQ}/signers/{SIGNER}/remind")
    assert (res.status_code, res.json()["data"]["email_sent"]) == (200, True)
    _, ctx, args, _ = service.only()
    assert (ctx.company_id, ctx.user_id, args) == (company, user.id, (REQ, SIGNER))

  async def test_answers_once_a_day_with_429_and_a_signing_in_progress_with_409(self, client: httpx.AsyncClient, company: UUID, service: Service) -> None:
    for code, http in (("SIGNING_REMIND_TOO_SOON", 429), ("SIGNING_SESSION_ACTIVE", 409)):
      service.answers["remind_signer"] = refused(code)
      assert (await client.post(f"/signing-requests/{REQ}/signers/{SIGNER}/remind")).status_code == http


class TestAvailability:
  @pytest.mark.parametrize("answer", [{"offered": True, "available": True}, {"offered": False, "available": False}])
  async def test_answers_what_the_active_company_may_do(self, client: httpx.AsyncClient, company: UUID, service: Service, answer: dict[str, bool]) -> None:
    service.answers["signing_availability"] = {**answer, "arsredovisning": False}
    res = await client.get("/signing/availability")
    assert (res.status_code, res.json()) == (200, {"data": {**answer, "arsredovisning": False}})
    assert res.headers["cache-control"] == "no-store"
    assert service.only()[2] == (company,)
