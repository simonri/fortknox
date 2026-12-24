"""Ports of the bank payment signing, usage and verification route tests of banking.api.10:

  payments/__tests__/second-signature-route.test.ts    (4)
  payments/__tests__/signing-psu-authoriser.test.ts    (4)
  payments/__tests__/signing-refusal-route.test.ts     (8)
  payments/verification/__tests__/route.test.ts        (6)
  payments/__tests__/routes.test.ts                    the signing bodies and the usage route; its cases over the real
                                                       libraries wait in test_payments_routes_libraries.py

The services the TS mocked are faked (they are still stubs)."""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.companies import trusted_origin
from api.models.user import User
from api.tests.banking.bank_feed_fakes import AsyncSpy, ctx_ids, install, ok, refused
from api.tests.banking.conftest import set_role
from api.tests.ledger.conftest import anonymous
from api.transactions.payments import order_availability, order_signing, usage
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

ORDER = "11111111-1111-4111-8111-111111111111"
BATCH = "44444444-4444-4444-8444-444444444444"
ORIGIN = "https://app.accounted.se"
UA = {"x-forwarded-for": "203.0.113.9", "user-agent": "Browser/1.0"}
VIEW = {
  "batch_id": BATCH,
  "status": "awaiting_signature",
  "challenge": None,
  "failure_code": None,
  "step": None,
  "second_signature_here": False,
  "orders": [],
}

SIGNING = f"/payments/signing/{BATCH}"
DOORS: list[tuple[str, str, dict[str, Any]]] = [
  ("start_payment_signing", "/payments/signing", {"order_ids": [ORDER], "method": "qr"}),
  ("restart_payment_signing", f"{SIGNING}/restart", {"method": "qr"}),
  ("start_second_signature", f"{SIGNING}/second-signature", {"method": "qr"}),
  ("poll_payment_signing", f"{SIGNING}/poll", {}),
]


def code(res: httpx.Response) -> tuple[int, str]:
  return res.status_code, res.json()["error"]["code"]


@pytest.fixture(autouse=True)
def signing(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncSpy]:
  monkeypatch.setattr(trusted_origin, "resolve_request_app_origin", AsyncSpy(ORIGIN))
  return install(monkeypatch, order_signing, *(name for name, _, _ in DOORS), answer=ok(VIEW))


@pytest.fixture(autouse=True)
def verification(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncSpy]:
  return install(monkeypatch, order_availability, "get_company_payment_verification", "start_company_payment_verification")


@pytest.mark.parametrize(
  ("method", "url", "body"),
  [
    *(("POST", url, body) for _, url, body in DOORS),
    ("GET", "/payments/usage", None),
    ("GET", "/payments/verification", None),
    ("POST", "/payments/verification", {}),
  ],
)
async def test_answers_401_without_a_session_before_any_service_is_asked(
  app: FastAPI, company: UUID, signing: dict[str, AsyncSpy], verification: dict[str, AsyncSpy], method: str, url: str, body: Any
) -> None:
  assert (await anonymous(app, method, url, **({} if body is None else {"json": body}))).status_code == 401
  assert [spy.calls for spy in (signing | verification).values()] == [[]] * 6


@pytest.mark.parametrize(("name", "url", "body"), DOORS)
async def test_a_viewer_signs_nothing(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, signing: dict[str, AsyncSpy], name: str, url: str, body: Any
) -> None:
  """requireWrite, which the TS mocked away."""
  await set_role(session, company, user.id, "viewer")
  assert (await client.post(url, json=body)).status_code == 403
  assert signing[name].calls == []


class TestSigning:
  async def test_accepts_the_bankid_methods_and_the_bank_page_nothing_else(
    self, client: httpx.AsyncClient, company: UUID, signing: dict[str, AsyncSpy]
  ) -> None:
    assert (await client.post("/payments/signing", json={"order_ids": [ORDER], "method": "phone"})).status_code == 400
    assert signing["start_payment_signing"].calls == []
    signing["start_payment_signing"].answer = refused("PAYMENTS_UNAVAILABLE")
    assert (await client.post("/payments/signing", json={"order_ids": [ORDER], "method": "redirect"})).status_code == 403

  @pytest.mark.parametrize("order_ids", [None, [], ["not-a-uuid"], [ORDER] * 101])
  async def test_needs_one_to_a_hundred_orders(self, client: httpx.AsyncClient, company: UUID, signing: dict[str, AsyncSpy], order_ids: Any) -> None:
    assert (await client.post("/payments/signing", json={"order_ids": order_ids, "method": "qr"})).status_code == 400
    assert signing["start_payment_signing"].calls == []

  async def test_restart_needs_a_method(self, client: httpx.AsyncClient, company: UUID, signing: dict[str, AsyncSpy]) -> None:
    assert (await client.post(f"{SIGNING}/restart", json={})).status_code == 400
    assert signing["restart_payment_signing"].calls == []

  async def test_hands_each_door_what_the_person_asked_for(self, client: httpx.AsyncClient, company: UUID, user: User, signing: dict[str, AsyncSpy]) -> None:
    signer = {"personalNumber": None, "ipAddress": "203.0.113.9", "userAgent": "Browser/1.0"}
    asked = {"method": "qr", "signer": signer, "returnOrigin": ORIGIN}
    for (name, url, body), expected in zip(
      DOORS,
      [{"orderIds": [ORDER], **asked}, {"batchId": BATCH, **asked}, {"batchId": BATCH, **asked}, {"batchId": BATCH, "signer": signer}],
      strict=True,
    ):
      res = await client.post(url, json=body, headers=UA)
      assert (res.status_code, res.json()) == (200, {"data": VIEW})
      ctx, input_ = signing[name].last
      assert ctx_ids(ctx) == (company, user.id)
      assert input_ == expected


class TestSecondSignature:
  URL = f"{SIGNING}/second-signature"

  @pytest.mark.parametrize("body", [{}, {"method": "phone"}])
  async def test_answers_400_without_a_method_the_bank_signs_with(
    self, client: httpx.AsyncClient, company: UUID, signing: dict[str, AsyncSpy], body: Any
  ) -> None:
    assert (await client.post(self.URL, json=body)).status_code == 400
    assert signing["start_second_signature"].calls == []

  async def test_hands_the_signing_the_method_and_the_other_signatorys_number_to_the_service_and_answers_its_view(
    self, client: httpx.AsyncClient, company: UUID, user: User, signing: dict[str, AsyncSpy]
  ) -> None:
    res = await client.post(self.URL, json={"method": "qr", "personal_number": "198505051238"}, headers=UA)
    assert (res.status_code, res.json()["data"]["batch_id"], res.json()["data"]["status"]) == (200, BATCH, "awaiting_signature")
    ctx, input_ = signing["start_second_signature"].last
    assert ctx_ids(ctx) == (company, user.id)
    assert input_ == {
      "batchId": BATCH,
      "method": "qr",
      "signer": {"personalNumber": "198505051238", "ipAddress": "203.0.113.9", "userAgent": "Browser/1.0"},
      "returnOrigin": ORIGIN,
    }

  async def test_passes_the_refusals_through_the_same_person_409_an_unknown_signing_404(
    self, client: httpx.AsyncClient, company: UUID, signing: dict[str, AsyncSpy]
  ) -> None:
    signing["start_second_signature"].answer = refused("PAYMENT_SECOND_SIGNER_SAME_PERSON")
    assert code(await client.post(self.URL, json={"method": "qr", "personal_number": "198001019879"})) == (409, "PAYMENT_SECOND_SIGNER_SAME_PERSON")
    signing["start_second_signature"].answer = refused("PAYMENT_ORDER_NOT_FOUND")
    assert code(await client.post(self.URL, json={"method": "qr"})) == (404, "PAYMENT_ORDER_NOT_FOUND")


class TestNordeaLogonId:
  """The Nordea Corporate Netbank logon id the signer typed; the party builder decides whether it goes to the bank."""

  async def test_answers_400_for_a_logon_id_that_is_not_text(self, client: httpx.AsyncClient, company: UUID, signing: dict[str, AsyncSpy]) -> None:
    assert (await client.post("/payments/signing", json={"order_ids": [ORDER], "method": "qr", "psu_authoriser_id": 42})).status_code == 400
    assert signing["start_payment_signing"].calls == []

  async def test_carries_it_on_the_start_the_restart_and_the_poll_trimmed_and_leaves_the_key_out_when_nothing_was_typed(
    self, client: httpx.AsyncClient, company: UUID, signing: dict[str, AsyncSpy]
  ) -> None:
    body = {"order_ids": [ORDER], "method": "qr", "personal_number": "199001011239", "psu_authoriser_id": " corp-user-1 "}
    assert (await client.post("/payments/signing", json=body, headers=UA)).status_code == 200
    assert signing["start_payment_signing"].last[1]["signer"] == {
      "personalNumber": "199001011239",
      "ipAddress": "203.0.113.9",
      "userAgent": "Browser/1.0",
      "psuAuthoriserId": "corp-user-1",
    }
    await client.post(f"{SIGNING}/restart", json={"method": "same_device", "psu_authoriser_id": "corp-user-1"})
    assert signing["restart_payment_signing"].last[1]["signer"]["psuAuthoriserId"] == "corp-user-1"
    await client.post(f"{SIGNING}/poll", json={"psu_authoriser_id": "corp-user-1"})
    assert signing["poll_payment_signing"].last[1]["signer"]["psuAuthoriserId"] == "corp-user-1"
    await client.post(f"{SIGNING}/poll", json={"personal_number": "199001011239"})
    assert "psuAuthoriserId" not in signing["poll_payment_signing"].last[1]["signer"]

  async def test_passes_a_refusal_of_the_signing_service_through_a_malformed_logon_id_included_and_404_for_an_unknown_signing(
    self, client: httpx.AsyncClient, company: UUID, signing: dict[str, AsyncSpy]
  ) -> None:
    signing["start_payment_signing"].answer = refused("VALIDATION_ERROR", details={"field": "psu_authoriser_id", "reason": "invalid"})
    res = await client.post("/payments/signing", json={"order_ids": [ORDER], "method": "qr", "psu_authoriser_id": "a;b"})
    assert (res.status_code, res.json()["error"]["details"]["field"]) == (400, "psu_authoriser_id")
    signing["poll_payment_signing"].answer = refused("NOT_FOUND")
    assert (await client.post(f"{SIGNING}/poll", json={"psu_authoriser_id": "corp-user-1"})).status_code == 404


def lines(logged: Any, level: str) -> list[dict[str, Any]]:
  return [line for line in logged if line["log_level"] == level]


@pytest.mark.parametrize(("name", "url", "body"), DOORS)
class TestBankRefusal:
  """A bank that refuses a signing answers the same on every try: a 4xx, logged at warn. One that does not answer is a 5xx."""

  async def test_answers_the_banks_refusal_as_a_422_and_logs_it_at_warn_with_the_banks_code(
    self, client: httpx.AsyncClient, company: UUID, signing: dict[str, AsyncSpy], name: str, url: str, body: Any
  ) -> None:
    signing[name].answer = refused("PAYMENT_PROVIDER_REFUSED", details={"provider_code": "RESOURCE_BLOCKED"})
    with capture_logs() as logged:
      res = await client.post(url, json=body)
    assert code(res) == (422, "PAYMENT_PROVIDER_REFUSED")
    # The screen still reads the bank's code from the body.
    assert res.json()["error"]["details"]["provider_code"] == "RESOURCE_BLOCKED"
    assert any("PAYMENT_PROVIDER_REFUSED" in str(line) and "RESOURCE_BLOCKED" in str(line) for line in lines(logged, "warning"))
    # The session timeout logs its missing secret at error in the test environment.
    assert [line for line in lines(logged, "error") if "session-timeout" not in line["event"]] == []

  async def test_a_bank_that_does_not_answer_stays_a_5xx(
    self, client: httpx.AsyncClient, company: UUID, signing: dict[str, AsyncSpy], name: str, url: str, body: Any
  ) -> None:
    signing[name].answer = refused("PAYMENT_PROVIDER_UNAVAILABLE", details={"provider_code": "CONNECTOR_PAYMENTS_PROVIDER_FAILED"})
    with capture_logs() as logged:
      res = await client.post(url, json=body)
    assert code(res) == (503, "PAYMENT_PROVIDER_UNAVAILABLE")
    assert any("PAYMENT_PROVIDER_UNAVAILABLE" in str(line) and "CONNECTOR_PAYMENTS_PROVIDER_FAILED" in str(line) for line in lines(logged, "error"))


class TestUsage:
  @pytest.mark.parametrize(("query", "period"), [("?period=2026-10", "2026-10"), ("", None), ("?period=2026-13", None), ("?period=oktober", None)])
  async def test_answers_the_months_payments_and_accounts_against_the_plan(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch, query: str, period: str | None
  ) -> None:
    """The counting itself is src/lib/payments/usage.ts, banking.api.17."""
    answer = {"period": "2026-10", "payments_sent": 3, "accounts_used": 2, "extra_payments": 0}
    counted = install(monkeypatch, usage, "get_bank_payments_usage", answer=answer)["get_bank_payments_usage"]
    res = await client.get(f"/payments/usage{query}")
    assert (res.status_code, res.json()) == (200, {"data": answer})
    assert counted.last[1:] == (company, period)


VERIFIED = {"status": "valid", "valid_until": "2027-10-03", "state": "valid", "link_expires_at": None, "checked_at": "2026-10-13T10:00:00.000Z"}


class TestVerification:
  async def test_answers_the_verification_view_passing_refresh_only_when_asked(
    self, client: httpx.AsyncClient, company: UUID, user: User, verification: dict[str, AsyncSpy]
  ) -> None:
    get = verification["get_company_payment_verification"]
    get.answer = ok(VERIFIED)
    res = await client.get("/payments/verification")
    assert (res.status_code, res.json()) == (200, {"data": VERIFIED})
    assert (ctx_ids(get.last[0]), get.calls[-1][1]) == ((company, user.id), {"refresh": False})
    await client.get("/payments/verification?refresh=1")
    assert get.calls[-1][1] == {"refresh": True}

  async def test_maps_a_refusal_through_the_session_failure_envelope(self, client: httpx.AsyncClient, company: UUID, verification: dict[str, AsyncSpy]) -> None:
    verification["get_company_payment_verification"].answer = refused("PAYMENTS_UNAVAILABLE", details={"reason": "subscription"})
    assert code(await client.get("/payments/verification")) == (403, "PAYMENTS_UNAVAILABLE")

  async def test_starts_a_form_for_the_person_at_the_screen_on_an_empty_body(
    self, client: httpx.AsyncClient, company: UUID, user: User, verification: dict[str, AsyncSpy]
  ) -> None:
    start = verification["start_company_payment_verification"]
    link = {"url": "https://kyc.example/?i=1", "expires_at": "2026-10-14T10:00:00.000Z", "state": "form_open"}
    start.answer = ok(link)
    res = await client.post("/payments/verification")
    assert (res.status_code, res.json()) == (200, {"data": link})
    assert (ctx_ids(start.last[0]), start.calls[-1][1]) == ((company, user.id), {"handoff": False})

  async def test_passes_the_hand_off_to_a_firmatecknare_through(self, client: httpx.AsyncClient, company: UUID, verification: dict[str, AsyncSpy]) -> None:
    start = verification["start_company_payment_verification"]
    start.answer = ok({"url": "https://kyc.example/?i=2", "expires_at": "2026-10-14T10:00:00.000Z", "state": "awaiting_signatory"})
    assert (await client.post("/payments/verification", json={"handoff": True})).status_code == 200
    assert start.calls[-1][1] == {"handoff": True}

  async def test_is_400_on_a_malformed_body_and_403_for_a_viewer_asking_the_provider_for_neither(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, verification: dict[str, AsyncSpy]
  ) -> None:
    malformed = await client.post("/payments/verification", content="{not json", headers={"content-type": "application/json"})
    assert (malformed.status_code, malformed.json()) == (400, {"error": "Invalid JSON in request body", "type": "validation_error"})
    assert (await client.post("/payments/verification", json={"handoff": "yes"})).status_code == 400
    await set_role(session, company, user.id, "viewer")
    assert (await client.post("/payments/verification")).status_code == 403
    assert verification["start_company_payment_verification"].calls == []
