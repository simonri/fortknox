"""A meeting as the doors answer it (src/lib/bolaget/meetings/view.ts, which has no test of its own in Accounted): the minutes with their
sentences, the signers, the effects on the roles, and the signing state."""

from typing import Any

import httpx
import pytest
import pytest_asyncio
from api.corporate import people
from api.corporate.http import data_response
from api.corporate.meetings.store import load_decision
from api.corporate.meetings.view import build_meeting_view, get_meeting_view, list_meetings_view
from api.tests.corporate.meetings_world import MeetingWorld, meeting_world
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> MeetingWorld:
  world = await meeting_world(session, monkeypatch)

  async def load_register_parties(_session: Any, _company_id: Any, party_ids: Any) -> Any:
    return {party_id: party for party_id, party in world.register()["parties"].items() if party_id in party_ids}

  monkeypatch.setattr(people, "load_register_parties", load_register_parties)
  return world


async def viewed(world: MeetingWorld, meeting_id: str) -> dict[str, Any]:
  view = await get_meeting_view(world.ctx, meeting_id)
  assert view is not None
  assert data_response(view).status_code == 200
  return view


async def test_an_arsstamma_with_its_paragraphs_signers_and_effects(world: MeetingWorld) -> None:
  voting_list = {
    "as_of": "2027-05-10",
    "total_shares": 1000,
    "total_votes": 1000,
    "holders": [
      {"party_id": world.anna, "name": "Anna Ek", "kind": "person", "shares": 600, "votes": 600, "present": True, "proxy_name": None},
      {"party_id": world.bo, "name": "Bo Ek", "kind": "person", "shares": 400, "votes": 400, "present": False, "proxy_name": None},
    ],
  }
  meeting_id = await world.meeting(secretary_party_id=world.bo, voting_list=voting_list)
  await world.decision(meeting_id, 1, "ovrigt", {"topic": "val_ordforande"})
  election = await world.decision(meeting_id, 2, "val_styrelse", {"members": [{"party_id": world.bo, "name": "Bo Ek", "role": "styrelseledamot"}]})
  await world.set(meeting_id, "place = 'Stockholm'")
  view = await viewed(world, meeting_id)

  assert (view["title"], view["kind_label"], view["place"], view["status"]) == ("Årsstämma 2027-05-10", "Årsstämma", "Stockholm", "draft")
  assert (view["chair"], view["secretary"], view["adjusters"]) == (
    {"party_id": world.anna, "name": "Anna Ek"},
    {"party_id": world.bo, "name": "Bo Ek"},
    [],
  )
  assert view["kallelse_window"] == {"earliest": "2027-03-29", "latest": "2027-04-12"}
  assert view["fiscal_period"] is not None
  assert view["present"] == {"holders": 1, "shares": 600, "votes": 600}
  assert view["justering"] == "not_needed_holds_all_shares"
  assert [(s["name"], s["role_label"], s["has_email"]) for s in view["signers"]] == [("Bo Ek", "Protokollförare", False), ("Anna Ek", "Ordförande", True)]
  chairing, board = view["decisions"]
  assert "Anna Ek" in chairing["text_rendered"]
  assert (chairing["text"], board["corporate_decision_id"], board["outcome_label"]) == (None, election, "Bifallen")
  assert [(e["action"], e["party_id"]) for e in view["register_effects"]["planned"]] == [("add", world.bo), ("end", world.anna)]
  assert (view["signing"], view["signing_pending"]) == (None, False)


async def test_a_person_the_register_does_not_know_is_okand(world: MeetingWorld, monkeypatch: pytest.MonkeyPatch) -> None:
  async def nobody(*_args: Any) -> dict[str, Any]:
    return {}

  monkeypatch.setattr(people, "load_register_parties", nobody)
  view = await build_meeting_view(world.ctx, await world.record(await world.meeting()))
  assert (view["chair"]["name"], view["signers"][0]["name"], view["signers"][0]["has_email"]) == ("okänd", "okänd", False)


async def test_the_roles_in_office_decide_the_auditors_report_the_justering_and_the_warnings(world: MeetingWorld) -> None:
  former = {**world.role("r2", world.bo, "Bo Ek", "styrelseledamot"), "valid_to": "2026-12-31", "active": False}
  world.roles.append(former)
  meeting_id = await world.meeting()
  await world.decision(meeting_id, 1, "ovrigt", {"topic": "framlaggande"})
  await world.decision(meeting_id, 2, "val_styrelse", {"members": [{"party_id": world.anna, "name": "Anna Ek", "role": "styrelseledamot"}]})
  alone = await viewed(world, meeting_id)
  assert "revisionsberättelse" not in alone["decisions"][0]["text_rendered"]
  # One member and no suppleant after the election.
  assert "BOARD_NEEDS_SUPPLEANT" in [w["code"] for w in alone["warnings"]]
  world.roles.append(world.role("r3", world.bo, "Bo Ek", "revisor"))
  assert "revisionsberättelse" in (await viewed(world, meeting_id))["decisions"][0]["text_rendered"]
  board = await viewed(world, await world.meeting(kind="styrelsemote", organ="styrelse", fiscal_period_id=None))
  assert board["justering"] == "not_needed_single_member_board"


async def test_signed_minutes_are_no_longer_out_for_signing(world: MeetingWorld) -> None:
  meeting_id = await world.meeting(meeting_date="2027-02-20", status="held")
  await world.set(meeting_id, "signing_request_id = CAST(:r AS uuid)", r=await world.signing_request("completed", sealed=True))
  view = await viewed(world, meeting_id)
  assert (view["status"], view["signing_pending"], view["signing"]["status"]) == ("signed", False, "completed")


async def test_a_decision_id_that_is_none_names_no_decision(world: MeetingWorld) -> None:
  assert await load_decision(world.ctx, "inget-id") is None


async def test_board_minutes_have_a_number_and_no_kallelse_window(world: MeetingWorld) -> None:
  meeting_id = await world.meeting(kind="styrelsemote", organ="styrelse", fiscal_period_id=None)
  await world.set(meeting_id, "status = 'held', held_at = now()")
  view = await viewed(world, meeting_id)
  assert (view["title"], view["kallelse_window"], view["voting_list"], view["present"], view["fiscal_period"]) == ("Styrelsemöte nr 1", None, None, None, None)


async def test_the_signing_state_of_minutes_out_for_signing(world: MeetingWorld) -> None:
  meeting_id = await world.meeting(meeting_date="2027-02-20", status="held")
  request_id = await world.signing_request()
  signer = """INSERT INTO signing_request_signers (company_id, signing_request_id, position, name, role_label, token_hash)
    SELECT CAST(:c AS uuid), CAST(:r AS uuid), p, n, l, repeat(p::text, 64) FROM (VALUES (2, 'Bo Ek', NULL), (1, 'Anna Ek', 'Ordförande')) AS s (p, n, l)
    RETURNING 1"""
  await world.rows(signer, r=request_id)
  await world.set(meeting_id, "signing_request_id = CAST(:r AS uuid)", r=request_id)
  view = await viewed(world, meeting_id)
  assert (view["signing_pending"], view["signing"]["status"]) == (True, "open")
  assert view["signing"]["signers"] == [
    {"name": "Anna Ek", "role_label": "Ordförande", "status": "pending", "signed_at": None},
    {"name": "Bo Ek", "role_label": None, "status": "pending", "signed_at": None},
  ]


async def test_an_open_request_past_its_last_day_is_expired_until_the_meeting_follows_it(world: MeetingWorld) -> None:
  meeting_id = await world.meeting(meeting_date="2027-02-20", status="held")
  await world.set(meeting_id, "signing_request_id = CAST(:r AS uuid)", r=await world.signing_request(expires="-1 days"))
  assert (await build_meeting_view(world.ctx, await world.record(meeting_id)))["signing"]["status"] == "expired"
  followed = await viewed(world, meeting_id)
  assert (followed["signing"], followed["signing_pending"]) == (None, False)


async def test_the_list_is_newest_first_filtered_and_in_step_with_the_signing(world: MeetingWorld) -> None:
  held = await world.meeting(meeting_date="2027-02-20", status="held")
  await world.set(held, "signing_request_id = CAST(:r AS uuid)", r=await world.signing_request("cancelled"))
  board = await world.meeting(kind="styrelsemote", organ="styrelse", meeting_date="2027-06-01", fiscal_period_id=None)
  listed = await list_meetings_view(world.ctx)
  assert [(m["corporate_meeting_id"], m["signing_pending"]) for m in listed] == [(board, False), (held, False)]
  assert [m["corporate_meeting_id"] for m in await list_meetings_view(world.ctx, {"kind": "arsstamma", "fiscal_period_id": None})] == [held]
  assert [m["corporate_meeting_id"] for m in await list_meetings_view(world.ctx, {"kind": None, "fiscal_period_id": world.period})] == [held]


async def test_a_meeting_of_another_company_and_an_id_that_is_none_are_not_found(world: MeetingWorld, session: AsyncSession, monkeypatch: Any) -> None:
  other = await meeting_world(session, monkeypatch)
  assert await get_meeting_view(world.ctx, await other.meeting()) is None
  assert await get_meeting_view(world.ctx, "inget-id") is None


async def test_the_routes_answer_404_for_an_id_that_is_none(client: httpx.AsyncClient, company: Any) -> None:
  for method, url in (("GET", "/bolaget/meetings/inget-id"), ("DELETE", "/bolaget/meetings/inget-id"), ("DELETE", "/bolaget/meetings/inget-id/decisions/x")):
    res = await client.request(method, url)
    assert (res.status_code, res.json()["error"]["code"]) == (404, "CORPORATE_MEETING_NOT_FOUND")
