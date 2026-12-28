"""Ports of src/app/api/reminders/{automatic,ladder,overview,preview,send,batch/cron}/__tests__/route.test.ts. The reminders
library (invoicing.api.27, .28) is patched, as the TS mocked it."""

from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.invoices import (
  jobs,
  reminder_endpoints,
  reminders_automatic,
  reminders_dispatch,
  reminders_email_channel,
  reminders_invoice_ladder,
  reminders_overview,
  reminders_preview,
)
from api.invoices.reminders_facts import ReminderInvoiceNotFoundError
from api.invoices.reminders_preview import NoInvoiceToPreviewError
from api.models.user import User
from api.settings import settings
from api.tests.fixtures.pg import insert_user
from api.tests.invoicing.conftest import set_role
from api.tests.invoicing.test_collections_routes import Recorded, code, stand_in
from api.tests.ledger.conftest import anonymous
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["stand_in"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("company")]

A = "11111111-1111-4111-8111-111111111111"
B = "22222222-2222-4222-8222-222222222222"
STATE = {"on": True, "since": "2026-12-20T09:00:00Z", "eligible": True, "cleanStreak": 3}


def only_now(recorded: Recorded) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
  """The calls without their clock, which is an aware now."""
  calls = []
  for args, kwargs in recorded.calls:
    now = kwargs.pop("now")
    assert isinstance(now, datetime) and now.tzinfo is not None
    calls.append((args, kwargs))
  return calls


class TestTheDoor:
  @pytest.mark.parametrize(
    "path",
    [
      "/reminders/automatic",
      f"/reminders/invoice-imported?invoice_id={A}",
      f"/reminders/ladder?invoice_id={A}",
      "/reminders/offer-dismissal",
      "/reminders/overview",
      "/reminders/pending-batch",
      "/reminders/preview",
    ],
  )
  async def test_returns_401_when_not_authenticated_on_the_reads(self, app: FastAPI, path: str) -> None:
    assert (await anonymous(app, "GET", path)).status_code == 401

  @pytest.mark.parametrize(("path", "body"), [("/reminders/automatic", {"enabled": True}), ("/reminders/send", {"invoice_ids": [A]})])
  async def test_returns_401_when_not_authenticated_on_the_writes(self, app: FastAPI, path: str, body: dict[str, Any]) -> None:
    assert (await anonymous(app, "POST", path, json=body)).status_code == 401


class TestAutomatic:
  @pytest.fixture
  def changed(self, stand_in: Any) -> Recorded:
    recorded: Recorded = stand_in(reminders_automatic, "set_automatic_reminders", {"ok": True, "state": STATE})
    return recorded

  async def test_returns_403_for_a_member_who_is_not_an_owner_or_administrator(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, changed: Recorded
  ) -> None:
    await set_role(session, company, user.id, "member")
    assert (await client.post("/reminders/automatic", json={"enabled": True})).status_code == 403
    assert changed.calls == []

  async def test_returns_400_without_a_boolean(self, client: httpx.AsyncClient, changed: Recorded) -> None:
    assert (await client.post("/reminders/automatic", json={"enabled": "yes"})).status_code == 400
    assert changed.calls == []

  async def test_refuses_before_three_clean_batches(self, client: httpx.AsyncClient, changed: Recorded) -> None:
    changed.answer = {"ok": False, "code": "REMINDERS_AUTOMATIC_NOT_YET"}
    res = await client.post("/reminders/automatic", json={"enabled": True})
    assert (res.status_code, code(res)) == (409, "REMINDERS_AUTOMATIC_NOT_YET")

  @pytest.mark.parametrize("enabled", [True, False])
  async def test_changes_it_as_the_person_and_answers_the_state(
    self, client: httpx.AsyncClient, company: UUID, user: User, changed: Recorded, enabled: bool
  ) -> None:
    res = await client.post("/reminders/automatic", json={"enabled": enabled})
    assert (res.status_code, res.json()) == (200, {"data": STATE})
    assert only_now(changed) == [((), {"company_id": company, "enabled": enabled, "user_id": user.id})]

  async def test_answers_the_active_companys_state(self, client: httpx.AsyncClient, company: UUID, stand_in: Any) -> None:
    state = {"on": False, "since": None, "eligible": True, "cleanStreak": 3}
    read = stand_in(reminders_automatic, "load_automatic_reminder_state", state)
    assert (await client.get("/reminders/automatic")).json() == {"data": state}
    assert read.calls == [((company,), {})]


class TestLadder:
  LADDER = {"on": True, "follows": False, "days": [15, 30, 45]}

  @pytest.fixture
  def ladder(self, stand_in: Any) -> Recorded:
    recorded: Recorded = stand_in(reminders_invoice_ladder, "load_invoice_reminder_ladder", self.LADDER)
    return recorded

  @pytest.mark.parametrize("query", ["", "?invoice_id=nope"])
  async def test_returns_400_without_a_valid_invoice_id(self, client: httpx.AsyncClient, ladder: Recorded, query: str) -> None:
    assert (await client.get(f"/reminders/ladder{query}")).status_code == 400
    assert ladder.calls == []

  async def test_answers_the_invoices_place_on_the_ladder_for_the_active_company(self, client: httpx.AsyncClient, company: UUID, ladder: Recorded) -> None:
    res = await client.get("/reminders/ladder", params={"invoice_id": A})
    assert (res.status_code, res.json()) == (200, {"data": self.LADDER})
    assert only_now(ladder) == [((company, A), {})]

  async def test_answers_404_for_an_invoice_that_is_not_the_companys(self, client: httpx.AsyncClient, ladder: Recorded) -> None:
    ladder.answer = ReminderInvoiceNotFoundError()
    res = await client.get("/reminders/ladder", params={"invoice_id": A})
    assert (res.status_code, code(res)) == (404, "INVOICE_NOT_FOUND")


class TestOverview:
  OVERVIEW = {"available": True, "enabled": False, "pickable": []}
  SUMMARY = {"available": True, "enabled": False, "enabledAt": None, "collectionsConnected": False, "offerableCount": 2}

  @pytest.fixture
  def reads(self, stand_in: Any) -> tuple[Recorded, Recorded]:
    return (
      stand_in(reminders_overview, "load_reminder_overview", self.OVERVIEW),
      stand_in(reminders_overview, "load_reminder_summary", self.SUMMARY),
    )

  @pytest.mark.parametrize("query", ["", "?view=full"])
  async def test_answers_the_active_companys_overview(self, client: httpx.AsyncClient, company: UUID, reads: tuple[Recorded, Recorded], query: str) -> None:
    overview, summary = reads
    assert (await client.get(f"/reminders/overview{query}")).json() == {"data": self.OVERVIEW}
    assert only_now(overview) == [((company,), {})]
    assert summary.calls == []

  async def test_answers_only_the_summary_for_view_summary_without_building_the_pick_list(
    self, client: httpx.AsyncClient, company: UUID, reads: tuple[Recorded, Recorded]
  ) -> None:
    overview, summary = reads
    assert (await client.get("/reminders/overview?view=summary")).json() == {"data": self.SUMMARY}
    assert only_now(summary) == [((company,), {})]
    assert overview.calls == []

  async def test_returns_400_for_an_unknown_view(self, client: httpx.AsyncClient, reads: tuple[Recorded, Recorded]) -> None:
    assert (await client.get("/reminders/overview?view=everything")).status_code == 400
    assert [r.calls for r in reads] == [[], []]


class TestOfferDismissal:
  """Fortknox-only: InvoiceListReminders.tsx read the caller's notice_dismissals row through supabase-js."""

  async def dismiss(self, session: AsyncSession, company_id: UUID, user_id: UUID, notice: str = reminders_overview.TURN_ON_OFFER_NOTICE_ID) -> None:
    await session.execute(
      text("INSERT INTO notice_dismissals (company_id, user_id, notice_id) VALUES (:c, :u, :n)"), {"c": company_id, "u": user_id, "n": notice}
    )

  async def dismissed(self, client: httpx.AsyncClient) -> bool:
    res = await client.get("/reminders/offer-dismissal")
    assert res.status_code == 200
    answer: bool = res.json()["data"]["dismissed"]
    return answer

  async def test_answers_whether_the_caller_dismissed_the_offer_for_this_company(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    colleague = await insert_user(session)
    elsewhere = await make_company(session, user, active=False)
    await self.dismiss(session, company, colleague)
    await self.dismiss(session, elsewhere, user.id)
    await self.dismiss(session, company, user.id, "another_notice")
    assert await self.dismissed(client) is False
    await self.dismiss(session, company, user.id)
    assert await self.dismissed(client) is True

  async def test_the_id_is_the_webs(self) -> None:
    turn_on = Path(__file__).parents[6] / "apps/web/src/lib/reminders/turn-on.ts"
    assert f'TURN_ON_OFFER_NOTICE_ID = "{reminders_overview.TURN_ON_OFFER_NOTICE_ID}"' in turn_on.read_text()


class TestPreview:
  PREVIEW = {"invoiceId": "inv-1", "level": 2, "subject": "Andra påminnelsen", "html": "<p/>", "invoiceNumber": "F-1", "to": "kund@example.se"}

  @pytest.fixture
  def rendered(self, stand_in: Any) -> Recorded:
    recorded: Recorded = stand_in(reminders_preview, "render_reminder_preview", self.PREVIEW)
    return recorded

  @pytest.mark.parametrize("query", ["invoice_id=nope", "level=4"])
  async def test_returns_400_for_a_bad_invoice_id_or_level(self, client: httpx.AsyncClient, rendered: Recorded, query: str) -> None:
    assert (await client.get(f"/reminders/preview?{query}")).status_code == 400
    assert rendered.calls == []

  async def test_renders_the_preview_for_the_active_company(self, client: httpx.AsyncClient, company: UUID, rendered: Recorded) -> None:
    res = await client.get(f"/reminders/preview?invoice_id={A}&level=2")
    assert (res.status_code, res.json()) == (200, {"data": self.PREVIEW})
    await client.get("/reminders/preview")
    assert only_now(rendered) == [((company,), {"invoice_id": A, "level": 2}), ((company,), {"invoice_id": None, "level": None})]

  @pytest.mark.parametrize(
    ("error", "expected"), [(NoInvoiceToPreviewError(), "REMINDER_NO_INVOICE_TO_PREVIEW"), (ReminderInvoiceNotFoundError(), "INVOICE_NOT_FOUND")]
  )
  async def test_answers_404_with_no_invoice_to_show_it_with(self, client: httpx.AsyncClient, rendered: Recorded, error: Exception, expected: str) -> None:
    rendered.answer = error
    res = await client.get("/reminders/preview")
    assert (res.status_code, code(res)) == (404, expected)


class Mailer:
  configured = True

  def is_configured(self) -> bool:
    return self.configured


class TestSend:
  @pytest.fixture
  def mailer(self, monkeypatch: pytest.MonkeyPatch) -> Mailer:
    """Reminders on, a paying company outside the sandbox and mail set up."""
    mailer = Mailer()

    async def passes(*_args: Any, **_kwargs: Any) -> None:
      return None

    monkeypatch.setattr(settings, "REMINDERS_SENDING_ENABLED", "true")
    monkeypatch.setattr(reminder_endpoints.onboarding_service, "guard_sandbox", passes)
    monkeypatch.setattr(reminder_endpoints, "require_capability", passes)
    monkeypatch.setattr(reminder_endpoints, "get_email_service", lambda: mailer)
    monkeypatch.setattr(reminders_email_channel, "create_email_reminder_channel", lambda service: ("channel", service))
    return mailer

  @pytest.fixture
  def sent(self, mailer: Mailer, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """What dispatch answers per invoice (an exception is raised); `calls` records its inputs."""
    answers: dict[str, Any] = {"calls": []}

    async def dispatch(_session: Any, *, log: Any, **given: Any) -> dict[str, Any]:
      answers["calls"].append(given)
      answer = answers[given["invoice_id"]]
      if isinstance(answer, Exception):
        raise answer
      return dict(answer)

    monkeypatch.setattr(reminders_dispatch, "dispatch_reminder", dispatch)
    return answers

  @pytest.mark.parametrize("ids", [[], ["nope"], [str(UUID(int=i, version=4)) for i in range(51)]])
  async def test_returns_400_without_invoices(self, client: httpx.AsyncClient, sent: dict[str, Any], ids: list[str]) -> None:
    assert (await client.post("/reminders/send", json={"invoice_ids": ids})).status_code == 400
    assert sent["calls"] == []

  async def test_refuses_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, sent: dict[str, Any]) -> None:
    await set_role(session, company, user.id, "viewer")
    assert (await client.post("/reminders/send", json={"invoice_ids": [A]})).status_code == 403
    assert sent["calls"] == []

  async def test_refuses_while_reminders_cannot_be_sent_or_mail_is_not_set_up(
    self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, mailer: Mailer, sent: dict[str, Any]
  ) -> None:
    monkeypatch.setattr(settings, "REMINDERS_SENDING_ENABLED", None)
    res = await client.post("/reminders/send", json={"invoice_ids": [A]})
    assert (res.status_code, code(res)) == (409, "REMINDERS_UNAVAILABLE")
    monkeypatch.setattr(settings, "REMINDERS_SENDING_ENABLED", "true")
    mailer.configured = False
    res = await client.post("/reminders/send", json={"invoice_ids": [A]})
    assert (res.status_code >= 400, code(res)) == (True, "INVOICE_SEND_EMAIL_NOT_CONFIGURED")
    assert sent["calls"] == []

  @pytest.mark.parametrize("gate", ["guard_sandbox", "require_capability"])
  async def test_never_sends_from_the_sandbox_or_without_the_capability(
    self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, sent: dict[str, Any], gate: str
  ) -> None:
    async def refuse(*_args: Any, **_kwargs: Any) -> JSONResponse:
      return JSONResponse({"error": {"code": gate}}, 403)

    monkeypatch.setattr(reminder_endpoints.onboarding_service if gate == "guard_sandbox" else reminder_endpoints, gate, refuse)
    res = await client.post("/reminders/send", json={"invoice_ids": [A]})
    assert (res.status_code, code(res)) == (403, gate)
    assert sent["calls"] == []

  async def test_sends_each_picked_invoice_once_as_the_persons_own_pick_and_answers_each_outcome(
    self, client: httpx.AsyncClient, company: UUID, user: User, mailer: Mailer, sent: dict[str, Any]
  ) -> None:
    receipt = {"status": "sent", "reminderId": "rem-a", "level": 1, "providerMessageId": "m", "recorded": True}
    sent.update({A: receipt, B: ReminderInvoiceNotFoundError()})
    res = await client.post("/reminders/send", json={"invoice_ids": [A, B, A], "bank_attested": True})
    assert res.status_code == 200
    assert res.json()["data"]["results"] == [{"invoice_id": A, **receipt}, {"invoice_id": B, "status": "skipped", "reason": "not_found"}]
    given = {"company_id": company, "actor_user_id": user.id, "mode": "manual", "bank_attested": True, "channel": ("channel", mailer)}
    assert sent["calls"] == [{"invoice_id": A, **given}, {"invoice_id": B, **given}]

  async def test_goes_on_after_one_that_failed_and_says_its_outcome_is_unknown(self, client: httpx.AsyncClient, sent: dict[str, Any]) -> None:
    sent.update({A: RuntimeError("mail down"), B: {"status": "skipped", "reason": "bank_stale"}})
    res = await client.post("/reminders/send", json={"invoice_ids": [A, B]})
    assert res.json()["data"]["results"] == [
      {"invoice_id": A, "status": "failed", "code": "INTERNAL_ERROR", "outcomeUnknown": True},
      {"invoice_id": B, "status": "skipped", "reason": "bank_stale"},
    ]
    assert [c["bank_attested"] for c in sent["calls"]] == [False, False]


class TestTheBatchCron:
  SUMMARY = {"enabled": True, "companies": 2, "staged": 1, "empty": 1, "failed": 0}

  async def test_stages_the_days_batches_and_stops_200_s_after_it_began(self, monkeypatch: pytest.MonkeyPatch) -> None:
    given: list[int] = []

    async def run(*, log: Any, deadline_ms: int) -> dict[str, Any]:
      given.append(deadline_ms)
      return self.SUMMARY

    monkeypatch.setattr(jobs, "run_reminder_batch_cron", run)
    before = int(jobs.now_utc().timestamp() * 1000)
    assert await jobs.run_reminders_batch() == self.SUMMARY
    [deadline] = given
    assert before + 200_000 - 1 <= deadline <= int(jobs.now_utc().timestamp() * 1000) + 200_000 + 1
    assert jobs.REMINDERS_TIME_LIMIT_MS == 300_000

  async def test_a_run_that_fails_is_recorded_as_failed(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def run(**_: Any) -> dict[str, Any]:
      raise RuntimeError("boom")

    monkeypatch.setattr(jobs, "run_reminder_batch_cron", run)
    with pytest.raises(RuntimeError, match="boom"):
      await jobs.run_reminders_batch()
