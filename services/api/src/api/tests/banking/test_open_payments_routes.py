"""Port of src/app/api/bank/open-payments/__tests__/routes.test.ts (33) and switch-routes.test.ts (5): the session routes of
the Open Payments bank feed, with the service functions faked as the TS mocked them.

The two cron describes ran the routes with a CRON_SECRET; the crons are actors (PLAN 4.5), so what is left of them is the
body (api.transactions.jobs) running the library function and answering its summary. The secret has no counterpart.
maxDuration 800 has none either: no platform cuts a request here, and what the case protects, that the import outlives the
answer, is the keep-alive case below.
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.companies import capabilities
from api.models.user import User
from api.tests.banking.bank_feed_fakes import CONNECTION, SIGNER_HEADERS, AsyncSpy, ctx_ids, install, ok, refused
from api.tests.banking.conftest import set_role
from api.tests.ledger.conftest import anonymous
from api.transactions import (
  bank_feed_cron,
  bank_feed_request_return,
  bank_feed_service,
  bank_feed_switch_campaign,
  bank_feed_switch_notifications,
  bank_feed_unended_consents,
  jobs,
)
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BASE = "/bank/open-payments"
ONE = f"{BASE}/connections/{CONNECTION}"
SERVICE = (
  "list_bank_feed_banks",
  "get_bank_feed_bank_details",
  "get_bank_feed_overview",
  "get_bank_feed_connection",
  "start_bank_feed_consent",
  "poll_bank_feed_consent",
  "restart_bank_feed_consent",
  "select_bank_feed_accounts",
  "sync_bank_feed_connection",
  "disconnect_bank_feed_connection",
)


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncSpy]:
  # The origin a redirect comes back to is resolved against the brands registry; here the request host is trusted as is.
  async def trusted(host: str | None, **_: Any) -> str:
    return f"https://{host or 'app.accounted.se'}"

  monkeypatch.setattr(bank_feed_request_return, "resolve_trusted_app_origin", trusted)
  monkeypatch.setattr(capabilities, "require_capability", AsyncSpy(None))
  return install(monkeypatch, bank_feed_service, *SERVICE, answer=ok({"ok": "yes"}))


async def post(client: httpx.AsyncClient, url: str, body: Any = None, **headers: str) -> httpx.Response:
  return await client.post(url, headers={**SIGNER_HEADERS, **headers}, **({} if body is None else {"json": body}))


class TestWithoutASession:
  @pytest.mark.parametrize(
    ("method", "url", "body"),
    [
      ("GET", f"{BASE}/banks", None),
      ("GET", f"{BASE}/banks/SWEDSESS", None),
      ("GET", f"{BASE}/connections", None),
      ("POST", f"{BASE}/connections", {"bic": "SWEDSESS", "method": "qr"}),
      ("POST", f"{ONE}/poll", None),
      ("POST", f"{ONE}/restart", None),
      ("POST", f"{ONE}/select", {"accounts": [{"uid": "A", "enabled": True}]}),
      ("POST", f"{ONE}/sync", None),
      ("GET", ONE, None),
      ("DELETE", ONE, None),
    ],
  )
  async def test_answers_401(self, app: FastAPI, company: UUID, service: dict[str, AsyncSpy], method: str, url: str, body: Any) -> None:
    res = await anonymous(app, method, url, **({} if body is None else {"json": body}))
    assert res.status_code == 401
    assert all(spy.calls == [] for spy in service.values())


class TestWriteGate:
  """Fortknox: the write permission the TS suite mocked away."""

  @pytest.mark.parametrize("url", [f"{BASE}/connections", f"{ONE}/poll", f"{ONE}/restart", f"{ONE}/select", f"{ONE}/sync"])
  async def test_a_viewer_is_refused(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, service: dict[str, AsyncSpy], url: str
  ) -> None:
    await set_role(session, company, user.id, "viewer")
    assert (await post(client, url, {})).status_code == 403
    assert all(spy.calls == [] for spy in service.values())


class TestCapabilityGate:
  """Fortknox: the bank_sync check the TS suite mocked open."""

  @pytest.mark.parametrize(
    ("url", "body"),
    [
      (f"{BASE}/connections", {"bic": "SWEDSESS", "method": "qr"}),
      (f"{ONE}/select", {"accounts": [{"uid": "A", "enabled": True}]}),
      (f"{ONE}/sync", None),
    ],
  )
  async def test_a_company_without_bank_sync_is_refused_before_the_bank(
    self, client: httpx.AsyncClient, company: UUID, service: dict[str, AsyncSpy], monkeypatch: pytest.MonkeyPatch, url: str, body: Any
  ) -> None:
    monkeypatch.setattr(capabilities, "require_capability", AsyncSpy(capabilities.capability_blocked_response("bank_sync")))
    res = await post(client, url, body)
    assert res.status_code == 403
    assert res.json()["capability"] == "bank_sync"
    assert all(spy.calls == [] for spy in service.values())


class TestBodies:
  async def test_post_connections_needs_a_bic_a_known_method_and_a_known_return_page(
    self, client: httpx.AsyncClient, company: UUID, service: dict[str, AsyncSpy]
  ) -> None:
    for body in (
      {"bic": "swed", "method": "qr"},
      {"bic": "SWEDSESS", "method": "popup"},
      {"bic": "SWEDSESS", "method": "redirect", "return_to": "/evil"},
      {"bic": "SWEDSESS", "method": "qr", "replace_connection_id": "nope"},
    ):
      assert (await post(client, f"{BASE}/connections", body)).status_code == 400
    assert service["start_bank_feed_consent"].calls == []

  async def test_get_bank_refuses_a_malformed_bic_without_asking_the_service(
    self, client: httpx.AsyncClient, company: UUID, service: dict[str, AsyncSpy]
  ) -> None:
    res = await client.get(f"{BASE}/banks/swed!")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"
    assert service["get_bank_feed_bank_details"].calls == []

  async def test_post_select_needs_accounts_with_a_uid_and_a_19xx_ledger_null_allowed(
    self, client: httpx.AsyncClient, company: UUID, service: dict[str, AsyncSpy]
  ) -> None:
    assert (await post(client, f"{ONE}/select", {"accounts": []})).status_code == 400
    assert (await post(client, f"{ONE}/select", {"accounts": [{"uid": "A", "enabled": True, "ledger_account": "3001"}]})).status_code == 400
    assert service["select_bank_feed_accounts"].calls == []


class TestAnswers:
  async def test_get_banks_answers_available_false_when_the_door_is_closed(
    self, client: httpx.AsyncClient, company: UUID, service: dict[str, AsyncSpy]
  ) -> None:
    # Pages ask this on load to choose which bank entry points to show: "not available" is the answer, not a refusal.
    service["list_bank_feed_banks"].answer = refused("OPEN_BANKING_NOT_AVAILABLE", details={"reason": "not_in_pilot"})
    res = await client.get(f"{BASE}/banks")
    assert res.status_code == 200
    assert res.json()["data"] == {"available": False, "banks": [], "reason": "not_in_pilot"}

  async def test_get_banks_still_fails_when_the_provider_does(self, client: httpx.AsyncClient, company: UUID, service: dict[str, AsyncSpy]) -> None:
    service["list_bank_feed_banks"].answer = refused("BANK_PROVIDER_UNAVAILABLE")
    res = await client.get(f"{BASE}/banks")
    assert res.status_code == 503
    assert res.json()["error"]["code"] == "BANK_PROVIDER_UNAVAILABLE"

  async def test_get_banks_answers_the_list_when_the_door_is_open(self, client: httpx.AsyncClient, company: UUID, service: dict[str, AsyncSpy]) -> None:
    service["list_bank_feed_banks"].answer = ok({"banks": [{"bic": "SWEDSESS", "name": "Swedbank", "logo_url": None, "decoupled": True, "redirect": None}]})
    res = await client.get(f"{BASE}/banks")
    assert res.status_code == 200
    assert len(res.json()["data"]["banks"]) == 1

  async def test_get_bank_answers_the_details_for_the_upper_cased_bic_and_names_an_unknown_bank(
    self, client: httpx.AsyncClient, company: UUID, service: dict[str, AsyncSpy]
  ) -> None:
    details = service["get_bank_feed_bank_details"]
    details.answer = ok({"bic": "SWEDSESS", "name": "Swedbank", "affiliates": [{"id": "08999", "name": "Sparbanken Nord"}]})
    res = await client.get(f"{BASE}/banks/swedsess")
    assert res.status_code == 200
    assert len(res.json()["data"]["affiliates"]) == 1
    assert details.last[0].company_id == company
    assert details.last[1] == "SWEDSESS"
    details.answer = refused("BANK_CONSENT_UNKNOWN_BANK")
    res = await client.get(f"{BASE}/banks/XXXXSESS")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "BANK_CONSENT_UNKNOWN_BANK"

  async def test_post_connections_with_the_redirect_method_passes_the_return_page_and_the_origin_the_request_came_to(
    self, client: httpx.AsyncClient, company: UUID, service: dict[str, AsyncSpy]
  ) -> None:
    start = service["start_bank_feed_consent"]
    start.answer = ok({"connection_id": CONNECTION, "attempt": {"challenge": {"approach": "redirect", "redirectUrl": "https://bank.example/sign"}}})
    res = await post(client, f"{BASE}/connections", {"bic": "SWEDSESS", "method": "redirect", "return_to": "connections"}, host="brand.example.se")
    assert res.status_code == 200
    assert res.json()["data"]["attempt"]["challenge"]["redirectUrl"] == "https://bank.example/sign"
    sent = start.last[1]
    assert (sent["method"], sent["returnTo"], sent["returnOrigin"]) == ("redirect", "connections", "https://brand.example.se")
    # Without a return page nothing is resolved.
    await post(client, f"{BASE}/connections", {"bic": "SWEDSESS", "method": "qr"})
    sent = start.last[1]
    assert (sent["method"], sent["returnTo"], sent["returnOrigin"]) == ("qr", None, None)

  async def test_post_connections_passes_the_body_the_signers_ip_and_user_agent_and_the_typed_personnummer(
    self, client: httpx.AsyncClient, company: UUID, user: User, service: dict[str, AsyncSpy]
  ) -> None:
    start = service["start_bank_feed_consent"]
    start.answer = ok({"connection_id": CONNECTION, "attempt": {"authorisation_id": "a"}})
    res = await post(
      client,
      f"{BASE}/connections",
      {
        "bic": "SWEDSESS",
        "method": "qr",
        "affiliated_aspsp_id": "08999",
        "account_context": "private",
        "personal_number": "19900101-1239",
        "replace_connection_id": CONNECTION,
      },
    )
    assert res.status_code == 200
    assert res.json()["data"]["connection_id"] == CONNECTION
    assert ctx_ids(start.last[0]) == (company, user.id)
    assert start.last[1] == {
      "bic": "SWEDSESS",
      "method": "qr",
      "affiliatedAspspId": "08999",
      "accountContext": "private",
      "replaceConnectionId": CONNECTION,
      "returnTo": None,
      "returnOrigin": None,
      "signer": {"personalNumber": "19900101-1239", "ipAddress": "203.0.113.9", "userAgent": "Browser/1.0"},
    }

  async def test_post_poll_works_without_a_body_carries_a_typed_personnummer_and_answers_404_for_a_row_the_company_does_not_have(
    self, client: httpx.AsyncClient, company: UUID, service: dict[str, AsyncSpy]
  ) -> None:
    poll = service["poll_bank_feed_consent"]
    poll.answer = refused("NOT_FOUND")
    res = await post(client, f"{ONE}/poll")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "NOT_FOUND"
    signer = {"personalNumber": None, "ipAddress": "203.0.113.9", "userAgent": "Browser/1.0"}
    assert poll.last[1] == {"connectionId": CONNECTION, "signer": signer}
    await post(client, f"{ONE}/poll", {"personal_number": "199001011239"})
    assert poll.last[1] == {"connectionId": CONNECTION, "signer": {**signer, "personalNumber": "199001011239"}}
    # A malformed body is read as none.
    await post(client, f"{ONE}/poll", {"personal_number": 42})
    assert poll.last[1]["signer"]["personalNumber"] is None
    await client.post(f"{ONE}/poll", content=b"{not json", headers=SIGNER_HEADERS)
    assert poll.last[1]["signer"]["personalNumber"] is None

  async def test_post_poll_answers_a_bank_refusal_as_a_4xx_with_the_banks_sentence(
    self, client: httpx.AsyncClient, company: UUID, service: dict[str, AsyncSpy]
  ) -> None:
    sentence = "Misslyckades på grund av ogiltig eller saknad användar- eller åtkomsträttighet. Ändra användarens rättigheter i internetbanken."
    poll = service["poll_bank_feed_consent"]
    poll.answer = refused("BANK_PROVIDER_REFUSED", details={"provider_code": "PSU_RIGHTS_MISSING"}, message_sv=sentence)
    res = await post(client, f"{ONE}/poll")
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "BANK_PROVIDER_REFUSED"
    assert res.json()["error"]["message"] == sentence
    # A bank that does not answer stays a 5xx: the poll asks again.
    poll.answer = refused("BANK_PROVIDER_UNAVAILABLE")
    assert (await post(client, f"{ONE}/poll")).status_code == 503

  async def test_post_restart_works_without_a_body_reads_an_optional_one_and_always_knows_the_origin_to_come_back_to(
    self, client: httpx.AsyncClient, company: UUID, service: dict[str, AsyncSpy]
  ) -> None:
    restart = service["restart_bank_feed_consent"]
    await post(client, f"{ONE}/restart")
    assert restart.last[1] == {
      "connectionId": CONNECTION,
      "method": None,
      "returnTo": None,
      "returnOrigin": "https://app.accounted.se",
      "signer": {"personalNumber": None, "ipAddress": "203.0.113.9", "userAgent": "Browser/1.0"},
    }
    await post(client, f"{ONE}/restart", {"method": "same_device", "personal_number": "199001011239"})
    assert (restart.last[1]["method"], restart.last[1]["returnTo"], restart.last[1]["signer"]["personalNumber"]) == ("same_device", None, "199001011239")
    await post(client, f"{ONE}/restart", {"method": "redirect", "return_to": "banking"})
    assert (restart.last[1]["method"], restart.last[1]["returnTo"], restart.last[1]["returnOrigin"]) == ("redirect", "banking", "https://app.accounted.se")
    # An unknown return page is read as none, like any other malformed optional body.
    await post(client, f"{ONE}/restart", {"method": "redirect", "return_to": "/evil"})
    assert (restart.last[1]["method"], restart.last[1]["returnTo"]) == (None, None)

  async def test_a_typed_nordea_corporate_netbank_logon_id_reaches_the_service_and_400_when_it_is_not_text(
    self, client: httpx.AsyncClient, company: UUID, service: dict[str, AsyncSpy]
  ) -> None:
    await post(client, f"{BASE}/connections", {"bic": "NDEASESS", "method": "qr", "personal_number": "199001011239", "psu_authoriser_id": " corp-user-1 "})
    assert service["start_bank_feed_consent"].last[1]["signer"]["psuAuthoriserId"] == "corp-user-1"
    await post(client, f"{ONE}/restart", {"method": "redirect", "psu_authoriser_id": "second-signer"})
    assert service["restart_bank_feed_consent"].last[1]["signer"]["psuAuthoriserId"] == "second-signer"
    await post(client, f"{ONE}/poll", {"psu_authoriser_id": "corp-user-1"})
    assert service["poll_bank_feed_consent"].last[1]["signer"]["psuAuthoriserId"] == "corp-user-1"
    # Nothing typed: no key at all.
    await post(client, f"{ONE}/poll", {"personal_number": "199001011239"})
    assert "psuAuthoriserId" not in service["poll_bank_feed_consent"].last[1]["signer"]
    assert (await post(client, f"{BASE}/connections", {"bic": "NDEASESS", "method": "qr", "psu_authoriser_id": 42})).status_code == 400

  async def test_post_select_forwards_the_selection_with_null_ledgers_and_the_keep_alive_and_maps_a_conflict(
    self, client: httpx.AsyncClient, company: UUID, service: dict[str, AsyncSpy]
  ) -> None:
    select = service["select_bank_feed_accounts"]
    select.answer = ok({"connection": {}, "sync": None, "sync_pending": True})
    accounts = [{"uid": "A", "enabled": True, "ledger_account": "1930"}, {"uid": "B", "enabled": False, "ledger_account": None}]
    assert (await post(client, f"{ONE}/select", {"accounts": accounts})).status_code == 200
    sent = dict(select.last[1])
    assert callable(sent.pop("keepAlive"))
    assert sent == {
      "connectionId": CONNECTION,
      "accounts": [{"uid": "A", "enabled": True, "ledgerAccount": "1930"}, {"uid": "B", "enabled": False, "ledgerAccount": None}],
      "method": None,
      "returnTo": None,
      "returnOrigin": None,
      "signer": {"personalNumber": None, "ipAddress": "203.0.113.9", "userAgent": "Browser/1.0"},
    }
    # The page to come back to rides along, so Svea's second consent can sign on the bank's page.
    one = [{"uid": "A", "enabled": True}]
    await post(client, f"{ONE}/select", {"accounts": one, "return_to": "connections"})
    assert (select.last[1]["returnTo"], select.last[1]["returnOrigin"]) == ("connections", "https://app.accounted.se")
    assert (await post(client, f"{ONE}/select", {"accounts": one, "return_to": "/evil"})).status_code == 400
    select.answer = refused("BANK_SELECTION_LEDGER_CONFLICT")
    res = await post(client, f"{ONE}/select", {"accounts": one})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "BANK_SELECTION_LEDGER_CONFLICT"

  async def test_post_select_lives_on_for_the_first_import_it_answers_before(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch, service: dict[str, AsyncSpy]
  ) -> None:
    """The kept-alive work runs after the answer and its failure never reaches the caller (the TS pinned maxDuration)."""
    ran: list[str] = []

    async def select(ctx: Any, input_: Any) -> Any:
      async def fails() -> None:
        ran.append("first")
        raise RuntimeError("the bank went away")

      async def works() -> None:
        ran.append("second")

      input_["keepAlive"](fails)
      input_["keepAlive"](works)
      ran.append("answered")
      return ok({"sync_pending": True})

    monkeypatch.setattr(bank_feed_service, "select_bank_feed_accounts", select)
    res = await post(client, f"{ONE}/select", {"accounts": [{"uid": "A", "enabled": True}]})
    assert res.status_code == 200
    assert ran == ["answered", "first", "second"]

  async def test_post_sync_answers_the_runners_result_and_its_cooldown_as_429(
    self, client: httpx.AsyncClient, company: UUID, service: dict[str, AsyncSpy]
  ) -> None:
    sync = service["sync_bank_feed_connection"]
    sync.answer = ok({"connection_id": CONNECTION, "bank": "Swedbank", "imported": 3, "duplicates": 0})
    res = await post(client, f"{ONE}/sync")
    assert res.status_code == 200
    assert res.json()["data"]["imported"] == 3
    sync.answer = refused("BANK_SYNC_COOLDOWN", details={"next_allowed_at": "soon"})
    res = await post(client, f"{ONE}/sync")
    assert res.status_code == 429
    assert res.json()["error"]["code"] == "BANK_SYNC_COOLDOWN"

  async def test_get_and_delete_connection_pass_the_id_through(self, client: httpx.AsyncClient, company: UUID, service: dict[str, AsyncSpy]) -> None:
    service["get_bank_feed_connection"].answer = ok({"connection_id": CONNECTION})
    assert (await client.get(ONE)).status_code == 200
    assert service["get_bank_feed_connection"].last[1] == CONNECTION
    service["disconnect_bank_feed_connection"].answer = ok({"connection_id": CONNECTION})
    res = await client.delete(ONE)
    assert res.status_code == 200
    assert res.json()["data"]["connection_id"] == CONNECTION
    assert service["disconnect_bank_feed_connection"].last[1] == CONNECTION


class TestSyncCron:
  async def test_runs_the_cron_and_answers_its_summary(self, monkeypatch: pytest.MonkeyPatch) -> None:
    summary = {"connector": True, "staleAttemptsRemoved": 1, "expired": 0, "due": 2, "synced": 2, "failed": 0, "skipped": {}}
    run = AsyncSpy(summary)
    monkeypatch.setattr(bank_feed_cron, "run_open_payments_cron", run)
    assert await jobs.run_open_payments_sync() == summary
    assert run.last[0] is jobs.AsyncSessionMaker
    assert run.calls[0][1]["started_at"] > 0


PROGRESS = {"campaign": {"on": True, "deadline": "2026-11-09", "days_left": 20, "passed": False}, "company": None, "totals": None}


class TestSwitchProgress:
  @pytest.fixture
  def progress(self, monkeypatch: pytest.MonkeyPatch) -> AsyncSpy:
    spy = AsyncSpy(PROGRESS)
    monkeypatch.setattr(bank_feed_switch_campaign, "get_bank_switch_progress", spy)
    return spy

  async def test_answers_401_without_a_session(self, app: FastAPI, company: UUID, progress: AsyncSpy) -> None:
    assert (await anonymous(app, "GET", f"{BASE}/switch-progress")).status_code == 401
    assert progress.calls == []

  async def test_answers_the_campaign_and_the_company_for_a_member_without_the_totals(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, progress: AsyncSpy
  ) -> None:
    await set_role(session, company, user.id, "member")
    res = await client.get(f"{BASE}/switch-progress")
    assert res.status_code == 200
    assert res.json()["data"] == PROGRESS
    assert progress.last[1] == company
    assert progress.calls[0][1] == {"totals": False}

  async def test_hands_an_owner_or_admin_the_totals(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, progress: AsyncSpy
  ) -> None:
    assert (await client.get(f"{BASE}/switch-progress")).status_code == 200
    await set_role(session, company, user.id, "admin")
    assert (await client.get(f"{BASE}/switch-progress")).status_code == 200
    assert [call[1] for call in progress.calls] == [{"totals": True}, {"totals": True}]


class TestSwitchRemindersCron:
  async def test_runs_the_reminders_across_companies_and_answers_the_summary(self, monkeypatch: pytest.MonkeyPatch) -> None:
    summary = {"campaign": True, "mails": False, "deadline": "2026-11-09", "days_left": 20, "sent": {"announcement": 0, "reminder": 0}, "totals": None}
    run = AsyncSpy(summary)
    monkeypatch.setattr(bank_feed_switch_notifications, "run_bank_switch_reminder_cron", run)
    assert await jobs.run_open_payments_switch_reminders() == summary
    assert run.last[0] is jobs.AsyncSessionMaker


class TestUnendedConsentsCron:
  """What the route of unended-consents-cron.test.ts does itself; the cases that drive the real run_unended_consent_cron
  (banking.api.12) are in test_unended_consents_cron.py."""

  async def test_runs_the_retry_across_companies_and_answers_the_summary(self, monkeypatch: pytest.MonkeyPatch) -> None:
    summary = {"skipped": False, "held": 5, "attempted": 5, "ended": 1, "alreadyEnded": 3, "kept": 1, "busy": 0, "errored": 0, "deferred": 0}
    run = AsyncSpy(summary)
    monkeypatch.setattr(bank_feed_unended_consents, "run_unended_consent_cron", run)
    assert await jobs.run_open_payments_unended_consents() == summary
    assert run.last[0] is jobs.AsyncSessionMaker

  async def test_answers_skipped_without_a_connector_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bank_feed_unended_consents, "run_unended_consent_cron", AsyncSpy({"skipped": True, "reason": "no_connector"}))
    assert await jobs.run_open_payments_unended_consents() == {"skipped": True, "reason": "no_connector"}
