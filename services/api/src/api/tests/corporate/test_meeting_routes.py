"""Port of src/app/api/bolaget/meetings/__tests__/routes.test.ts (23): meetings, decisions and signing by hand."""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.corporate.meetings import signing, store, view
from api.models.user import User
from api.tests.bookkeeping.conftest import anonymous, answers, error_code
from api.tests.corporate.conftest import done, outside_the_rollout, preview, refused, status
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

MEETING = "66666666-6666-4666-8666-666666666666"
BASE = "/bolaget/meetings"
ONE = f"{BASE}/{MEETING}"


class TestList:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    listed = answers(monkeypatch, view, "list_meetings_view")
    assert (await anonymous(app, "GET", BASE)).status_code == 401
    assert listed == []

  async def test_answers_404_outside_the_rollout_and_409_for_a_form_without_an_aktiebok(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await make_company(session, user, entity_type="enskild_firma")
    assert await status(client, "GET", BASE) == 409
    outside_the_rollout(monkeypatch)
    off = await client.get(BASE)
    assert off.status_code == 404
    assert error_code(off) == "BOLAGET_DISABLED"

  async def test_refuses_an_unknown_kind(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert await status(client, "GET", f"{BASE}?kind=fest") == 400

  async def test_lists_the_meetings(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    listed = answers(monkeypatch, view, "list_meetings_view", [{"corporate_meeting_id": MEETING, "kind": "arsstamma"}])
    res = await client.get(BASE, params={"kind": "arsstamma"})
    assert res.status_code == 200
    assert len(res.json()["data"]["meetings"]) == 1
    assert listed == [({"kind": "arsstamma", "fiscal_period_id": None},)]


class TestCreate:
  BOARD = {"kind": "styrelsemote", "meeting_date": "2027-05-10"}

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", BASE, json=self.BOARD)).status_code == 401

  async def test_refuses_an_unknown_field_and_a_bad_date(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    """A personnummer never rides along."""
    created = answers(monkeypatch, store, "create_meeting")
    assert await status(client, "POST", BASE, {**self.BOARD, "personnummer": "198001011234"}) == 400
    assert await status(client, "POST", BASE, {**self.BOARD, "meeting_date": "2027-13-40"}) == 400
    assert created == []

  async def test_answers_the_service_refusal_in_swedish(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, store, "create_meeting", refused("CORPORATE_MEETING_FISCAL_PERIOD_REQUIRED"))
    res = await client.post(BASE, json={"kind": "arsstamma", "meeting_date": "2027-05-10"})
    assert res.status_code == 400
    assert "räkenskapsåret" in res.json()["error"]["message"]

  async def test_creates_the_meeting(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, store, "create_meeting", done({"corporate_meeting_id": MEETING, "status": "draft"}, created=True))
    res = await client.post(BASE, json=self.BOARD)
    assert res.status_code == 201
    assert res.json()["data"]["corporate_meeting_id"] == MEETING


class TestOneMeeting:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", ONE)).status_code == 401

  async def test_answers_404_for_a_meeting_that_is_not_the_companys(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, view, "get_meeting_view", None)
    res = await client.get(ONE)
    assert res.status_code == 404
    assert error_code(res) == "CORPORATE_MEETING_NOT_FOUND"

  async def test_answers_the_meeting(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, view, "get_meeting_view", {"corporate_meeting_id": MEETING, "decisions": []})
    res = await client.get(ONE)
    assert res.status_code == 200
    assert res.json()["data"]["corporate_meeting_id"] == MEETING

  async def test_refuses_an_attendee_without_a_capacity_and_a_change_to_signed_minutes(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    answers(monkeypatch, store, "update_meeting", refused("CORPORATE_MEETING_LOCKED"))
    assert await status(client, "PATCH", ONE, {"attendees": [{"name": "Anna"}]}) == 400
    assert await status(client, "PATCH", ONE, {"place": "Kontoret"}) == 409

  async def test_keeps_a_held_meeting_and_deletes_a_draft(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, store, "delete_meeting", refused("CORPORATE_MEETING_NOT_DRAFT"), done({"corporate_meeting_id": MEETING}))
    assert await status(client, "DELETE", ONE) == 409
    assert await status(client, "DELETE", ONE) == 200


class TestDecisions:
  URL = f"{ONE}/decisions"

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", self.URL, json={"kind": "ovrigt"})).status_code == 401

  async def test_refuses_an_unknown_kind(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert await status(client, "POST", self.URL, {"kind": "fest"}) == 400

  async def test_answers_404_for_an_unknown_decision(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, store, "record_decision", refused("CORPORATE_DECISION_NOT_FOUND"))
    assert await status(client, "POST", self.URL, {"corporate_decision_id": MEETING, "outcome": "avslagen"}) == 404

  async def test_records_the_decision_on_the_meeting_in_the_path(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = answers(monkeypatch, store, "record_decision", done({"corporate_decision_id": "d1"}, created=True), done({"corporate_decision_id": "d1"}))
    payload = {"amount_per_share": 50, "share_count": 1000, "total_amount": 50000}
    assert await status(client, "POST", self.URL, {"kind": "utdelning", "payload": payload}) == 201
    assert (recorded[0][0]["corporate_meeting_id"], recorded[0][0]["kind"]) == (MEETING, "utdelning")
    # A changed decision, not a new one.
    assert await status(client, "POST", self.URL, {"kind": "utdelning", "payload": payload}) == 200


class TestHold:
  URL = f"{ONE}/hold"

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", self.URL)).status_code == 401

  async def test_answers_404_and_409_from_the_service(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, store, "hold_meeting", refused("CORPORATE_MEETING_NOT_FOUND"), refused("CORPORATE_MEETING_IN_FUTURE"))
    assert await status(client, "POST", self.URL) == 404
    assert await status(client, "POST", self.URL) == 409

  async def test_holds_the_meeting_or_previews_it_on_dry_run(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    held = answers(monkeypatch, store, "hold_meeting", preview({"sequence_number": 4}), done({"corporate_meeting_id": MEETING, "status": "held"}))
    res = await client.post(self.URL, params={"dry_run": "true"})
    assert res.json()["data"]["sequence_number"] == 4
    assert held[0] == (MEETING, {"dry_run": True})
    assert await status(client, "POST", self.URL) == 200


class TestSign:
  URL = f"{ONE}/sign"
  FORM = {"signed_on": "2027-05-12", "signature_names": "Anna Ek"}

  @staticmethod
  def multipart(fields: dict[str, str]) -> dict[str, Any]:
    return {name: (None, value) for name, value in fields.items()}

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", self.URL, files=self.multipart(self.FORM))).status_code == 401

  async def test_refuses_a_missing_signer_name(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    signed = answers(monkeypatch, signing, "sign_meeting_manually")
    assert (await client.post(self.URL, files=self.multipart({"signed_on": "2027-05-12"}))).status_code == 400
    # Not a form at all.
    assert (await client.post(self.URL, json=self.FORM)).status_code == 400
    assert signed == []

  async def test_signs_the_minutes_by_hand(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    signed = answers(monkeypatch, signing, "sign_meeting_manually", done({"corporate_meeting_id": MEETING, "status": "signed"}))
    assert (await client.post(self.URL, files=self.multipart(self.FORM))).status_code == 200
    assert signed[0] == (MEETING, {"signedOn": "2027-05-12", "signatureNames": "Anna Ek", "file": None})
    scanned = {**self.multipart(self.FORM), "file": ("protokoll.pdf", b"%PDF-1.4", "application/pdf")}
    assert (await client.post(self.URL, files=scanned)).status_code == 200
    assert signed[1][1]["file"] == {"name": "protokoll.pdf", "buffer": b"%PDF-1.4", "type": "application/pdf"}
