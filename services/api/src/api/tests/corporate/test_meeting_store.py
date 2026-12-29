"""Port of src/lib/bolaget/meetings/__tests__/services.test.ts: the store's cases (15 of 18; applyRegisterEffects' three are in
test_register_effects.py), and what its services do beside them. Meetings, decisions, deadlines and the årsredovisning narrative are real
rows; the aktiebok, the roles and the register's people answer what the TS mocks did."""

import json
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.corporate.meetings.store import (
  create_meeting,
  delete_decision,
  delete_meeting,
  hold_meeting,
  load_decision,
  load_decision_records,
  load_meeting_records,
  record_decision,
  update_meeting,
)
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.corporate.meetings_world import MeetingWorld, meeting_world
from api.tests.fixtures.pg import seed_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BOARD = {"kind": "styrelsemote", "meeting_date": "2027-05-10"}
DIVIDEND = {"amount_per_share": 50, "share_count": 1000, "total_amount": 50_000}


@pytest_asyncio.fixture
async def world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> MeetingWorld:
  return await meeting_world(session, monkeypatch)


class TestCreateMeeting:
  async def test_asks_for_the_fiscal_year_of_an_arsstamma_before_reading_anything(self, world: MeetingWorld) -> None:
    outcome = await create_meeting(world.ctx, {"kind": "arsstamma", "meeting_date": "2027-05-10"}, dry_run=True)
    assert (outcome.ok, outcome.code) == (False, "CORPORATE_MEETING_FISCAL_PERIOD_REQUIRED")
    assert world.asked == []

  async def test_refuses_a_fiscal_year_that_is_not_the_companys(self, world: MeetingWorld) -> None:
    other = await seed_company(world.session)
    arsstamma = {"kind": "arsstamma", "meeting_date": "2027-05-10", "fiscal_period_id": str(other.fiscal_period_id)}
    assert (await create_meeting(world.ctx, arsstamma, dry_run=True)).code == "CORPORATE_MEETING_FISCAL_PERIOD_NOT_FOUND"

  async def test_refuses_a_personnummer_anywhere_in_the_input(self, world: MeetingWorld) -> None:
    outcome = await create_meeting(world.ctx, {**BOARD, "chair_name": "Anna 19800101-1234"}, dry_run=True)
    assert (outcome.ok, outcome.code) == (False, "BOLAGET_PERSONNUMMER_IN_APP_ONLY")
    outcome = await create_meeting(world.ctx, {**BOARD, "adjuster_names": ["Anna 800101-1234"]}, dry_run=True)
    assert outcome.code == "BOLAGET_PERSONNUMMER_IN_APP_ONLY"

  async def test_never_mistakes_a_party_id_for_a_personnummer(self, world: MeetingWorld) -> None:
    party_id = "19800101-1234-4abc-8def-123456789abc"
    insert = "INSERT INTO parties (id, company_id, user_id, display_name, kind) VALUES (:id, :c, :u, 'Dora', 'person') RETURNING id"
    await world.rows(insert, id=party_id, u=world.ctx.user_id)
    outcome = await create_meeting(world.ctx, {**BOARD, "chair_party_id": party_id}, dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert outcome.preview["chair"]["party_id"] == party_id

  async def test_refuses_a_party_of_another_company(self, world: MeetingWorld) -> None:
    outcome = await create_meeting(world.ctx, {**BOARD, "secretary_party_id": str(uuid4())}, dry_run=False)
    assert (outcome.ok, outcome.code) == (False, "BOLAGET_PARTY_NOT_FOUND")

  async def test_previews_an_arsstamma_prefilled_from_the_arsredovisning_version_the_roles_and_the_aktiebok(self, world: MeetingWorld) -> None:
    amounts = {"total": 300_000, "carried_forward": 250_000}
    report = {"forvaltningsberattelse": {"resultatdisposition": "Förslag", "proposed_dividend": 50_000, "resultatdisposition_amounts": amounts}}
    await world.rows(
      """INSERT INTO annual_report_versions
        (company_id, fiscal_period_id, version_number, schema_version, framework, status, report_data, content_hash)
        VALUES (:c, CAST(:p AS uuid), 1, '1', 'k2', 'draft', '{}', repeat('1', 64)),
          (:c, CAST(:p AS uuid), 2, '1', 'k2', 'draft', CAST(:r AS jsonb), :h) RETURNING id""",
      p=world.period,
      r=json.dumps(report),
      h="0" * 64,
    )
    arsstamma = {"kind": "arsstamma", "meeting_date": "2027-05-10", "fiscal_period_id": world.period}
    outcome = await create_meeting(world.ctx, arsstamma, dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    preview = outcome.preview
    assert preview["organ"] == "bolagsstamma"
    assert preview["voting_list"] == {"as_of": "2027-05-10", "holders": 1, "total_shares": 1000}
    assert preview["warnings"] == []
    assert {"utdelning", "val_styrelse"} <= {a["kind"] for a in preview["agenda"]}
    assert await load_meeting_records(world.session, world.ctx.company_id) == []

    created = await create_meeting(world.ctx, arsstamma, dry_run=False)
    decisions = await load_decision_records(world.session, world.ctx.company_id, created.data["corporate_meeting_id"])
    terms = {d["kind"]: d["payload"] for d in decisions}
    # The amounts are stored as Accounted stored them: 50, not 50.0.
    assert json.dumps(terms["utdelning"]["amount_per_share"]) == "50"
    assert terms["ansvarsfrihet"]["persons"] == [{"party_id": world.anna, "name": "Anna Ek", "roles": ["styrelseledamot"], "granted": True}]
    assert set(await world.reminders(created.data["corporate_meeting_id"])) == {"kallelse", "handlingar", "protokoll"}

  async def test_warns_about_a_late_an_early_and_a_second_arsstamma(self, world: MeetingWorld) -> None:
    await world.meeting()
    arsstamma = {"kind": "arsstamma", "fiscal_period_id": world.period, "use_template": False}
    late = await create_meeting(world.ctx, {**arsstamma, "meeting_date": "2027-07-01"}, dry_run=True)
    assert [w["code"] for w in late.preview["warnings"]] == ["ARSSTAMMA_LATE", "ARSSTAMMA_EXISTS"]
    early = await create_meeting(world.ctx, {**arsstamma, "meeting_date": "2026-12-31"}, dry_run=True)
    assert [w["code"] for w in early.preview["warnings"]] == ["ARSSTAMMA_BEFORE_YEAR_END", "ARSSTAMMA_EXISTS"]
    assert early.preview["agenda"] == []

  async def test_creates_a_board_meeting_with_the_board_present_and_its_agenda_and_syncs_its_deadlines(self, world: MeetingWorld) -> None:
    outcome = await create_meeting(world.ctx, {**BOARD, "place": " Kontoret "}, dry_run=False)
    assert (outcome.ok, outcome.created) == (True, True)
    meeting_id = outcome.data["corporate_meeting_id"]
    expected = {"corporate_meeting_id": meeting_id, "organ": "styrelse", "status": "draft", "decisions_count": 4}
    assert outcome.data == {**BOARD, **expected}
    record = await world.record(meeting_id)
    assert (record["kind"], record["organ"], record["place"], record["voting_list"]) == ("styrelsemote", "styrelse", "Kontoret", {})
    assert record["attendees"] == [{"party_id": world.anna, "name": "Anna Ek", "capacity": "styrelseledamot", "present": True}]
    [row] = await world.rows("SELECT created_by FROM corporate_meetings WHERE company_id = :c")
    assert row.created_by == world.ctx.user_id
    assert [number for number, _ in await world.agenda(meeting_id)] == [1, 2, 3, 4]
    # A board meeting raises no stämma deadline.
    assert await world.reminders(meeting_id) == {}

  async def test_resolves_a_new_chair_by_name_in_the_register(self, world: MeetingWorld) -> None:
    per_capsulam = {"kind": "per_capsulam", "organ": "styrelse", "meeting_date": "2027-05-10", "chair_name": "Bo Ek"}
    outcome = await create_meeting(world.ctx, per_capsulam, dry_run=False)
    assert outcome.ok
    assert (outcome.data["organ"], outcome.data["decisions_count"]) == ("styrelse", 0)
    record = await world.record(outcome.data["corporate_meeting_id"])
    assert (record["chair_party_id"], record["attendees"]) == (world.bo, [])
    assert world.registered == [{"party_id": None, "name": "Bo Ek", "kind": "person"}]

  async def test_leaves_nothing_behind_when_a_paragraph_is_refused(self, world: MeetingWorld) -> None:
    await refuse_writes(world.session, "corporate_decisions")
    outcome = await create_meeting(world.ctx, BOARD, dry_run=False)
    assert (outcome.ok, outcome.code) == (False, "UNKNOWN_ERROR")
    assert await load_meeting_records(world.session, world.ctx.company_id) == []


class TestRecordDecision:
  async def _record(self, world: MeetingWorld, meeting_id: str, *, dry_run: bool = False, **over: Any) -> Any:
    return await record_decision(world.ctx, {"corporate_meeting_id": meeting_id, **over}, dry_run=dry_run)

  async def test_refuses_terms_that_do_not_fit_the_kind_naming_the_fields(self, world: MeetingWorld) -> None:
    outcome = await self._record(world, await world.meeting(), kind="utdelning", payload={"amount_per_share": 5})
    assert (outcome.ok, outcome.code) == (False, "CORPORATE_DECISION_PAYLOAD_INVALID")
    assert "share_count" in outcome.message_sv

  async def test_asks_what_kind_of_decision_it_is(self, world: MeetingWorld) -> None:
    outcome = await self._record(world, await world.meeting(), title="Något")
    assert (outcome.code, outcome.message_sv) == ("CORPORATE_DECISION_PAYLOAD_INVALID", "Ange vilken sorts beslut det är.")

  async def test_never_changes_signed_minutes_nor_minutes_out_for_signing(self, world: MeetingWorld) -> None:
    signed = await world.meeting(status="signed")
    assert (await self._record(world, signed, kind="ovrigt", dry_run=True)).code == "CORPORATE_MEETING_LOCKED"
    held = await world.meeting(status="held")
    await world.set(held, "signing_request_id = CAST(:r AS uuid)", r=await world.signing_request())
    assert (await self._record(world, held, kind="ovrigt", dry_run=True)).code == "CORPORATE_MEETING_SIGNING_PENDING"
    assert (await update_meeting(world.ctx, held, {"place": "Annan"}, dry_run=False)).code == "CORPORATE_MEETING_SIGNING_PENDING"

  async def test_adds_a_decision_before_the_closing_item_and_renumbers_the_paragraphs(self, world: MeetingWorld) -> None:
    meeting_id = await world.meeting()
    opening = await world.decision(meeting_id, 1, "ovrigt", {"topic": "oppnande"})
    closing = await world.decision(meeting_id, 2, "ovrigt", {"topic": "avslutande"})
    outcome = await self._record(world, meeting_id, kind="utdelning", payload=DIVIDEND)
    added = outcome.data["corporate_decision_id"]
    assert (outcome.ok, outcome.created, outcome.data["item_number"], outcome.data["kind"]) == (True, True, 2, "utdelning")
    assert await world.agenda(meeting_id) == [(1, opening), (2, added), (3, closing)]
    [decision] = [d for d in await load_decision_records(world.session, world.ctx.company_id, meeting_id) if d["id"] == added]
    assert (decision["title"], decision["outcome"], decision["payload"]) == ("Utdelning", "bifallen", DIVIDEND)

  async def test_changes_only_what_is_sent_and_moves_the_paragraph(self, world: MeetingWorld) -> None:
    meeting_id = await world.meeting()
    first = await world.decision(meeting_id, 1, "ovrigt", {"topic": "oppnande"})
    added = (await self._record(world, meeting_id, kind="utdelning", payload=DIVIDEND, votes_for=700, text="Egen.")).data["corporate_decision_id"]
    outcome = await self._record(world, meeting_id, corporate_decision_id=added, outcome="avslagen", text=None, item_number=1)
    assert (outcome.ok, outcome.created, outcome.data["item_number"]) == (True, False, 1)
    assert await world.agenda(meeting_id) == [(1, added), (2, first)]
    decision = (await load_decision_records(world.session, world.ctx.company_id, meeting_id))[0]
    assert (decision["outcome"], decision["text"], decision["votes_for"], decision["payload"]) == ("avslagen", None, 700, DIVIDEND)

  async def test_refuses_an_elected_party_that_is_not_the_companys(self, world: MeetingWorld) -> None:
    members = [{"party_id": str(uuid4()), "name": "Okänd", "role": "styrelseledamot"}]
    outcome = await self._record(world, await world.meeting(), kind="val_styrelse", payload={"members": members})
    assert outcome.code == "BOLAGET_PARTY_NOT_FOUND"

  async def test_deletes_a_paragraph_and_renumbers_the_rest(self, world: MeetingWorld) -> None:
    meeting_id = await world.meeting()
    ids = [await world.decision(meeting_id, n, "ovrigt") for n in (1, 2, 3)]
    assert (await delete_decision(world.ctx, meeting_id, str(uuid4()))).code == "CORPORATE_DECISION_NOT_FOUND"
    assert (await delete_decision(world.ctx, meeting_id, ids[0])).data == {"corporate_decision_id": ids[0]}
    assert await world.agenda(meeting_id) == [(1, ids[1]), (2, ids[2])]


class TestUpdateMeeting:
  def _voting_list(self, world: MeetingWorld) -> dict[str, Any]:
    holder = {"party_id": world.anna, "name": "Anna Ek", "kind": "person", "shares": 900, "votes": 900, "present": False, "proxy_name": "Ombud"}
    return {"as_of": "2027-05-10", "total_shares": 900, "total_votes": 900, "holders": [holder]}

  async def test_takes_the_rostlangd_again_when_the_date_moves_keeping_presence_by_holder(self, world: MeetingWorld) -> None:
    meeting_id = await world.meeting(voting_list=self._voting_list(world))
    outcome = await update_meeting(world.ctx, meeting_id, {"meeting_date": "2027-05-12"}, dry_run=True)
    assert (outcome.ok, outcome.dry_run, outcome.preview["voting_list_refreshed"]) == (True, True, True)
    assert world.asked == ["2027-05-12"]
    assert (await update_meeting(world.ctx, meeting_id, {"meeting_date": "2027-05-12"}, dry_run=False)).ok
    voting_list = (await world.record(meeting_id))["voting_list"]
    assert (voting_list["as_of"], voting_list["total_shares"]) == ("2027-05-12", 1000)
    [holder] = voting_list["holders"]
    assert (holder["shares"], holder["present"], holder["proxy_name"]) == (1000, False, "Ombud")
    assert (await world.reminders(meeting_id))["protokoll"] == "2027-05-26"

  async def test_marks_presence_and_keeps_an_ombud_the_input_does_not_mention(self, world: MeetingWorld) -> None:
    meeting_id = await world.meeting(voting_list=self._voting_list(world))
    await update_meeting(world.ctx, meeting_id, {"presence": [{"party_id": world.anna, "present": True}]}, dry_run=False)
    [holder] = (await world.record(meeting_id))["voting_list"]["holders"]
    assert (holder["present"], holder["proxy_name"], world.asked) == (True, "Ombud", [])
    await update_meeting(world.ctx, meeting_id, {"presence": [{"party_id": world.anna, "present": True, "proxy_name": None}]}, dry_run=False)
    assert (await world.record(meeting_id))["voting_list"]["holders"][0]["proxy_name"] is None

  async def test_changes_only_what_is_sent_and_clears_what_is_sent_empty(self, world: MeetingWorld) -> None:
    meeting_id = await world.meeting(place="Kontoret", notes="Kom ihåg")
    await update_meeting(world.ctx, meeting_id, {"notes": " ", "secretary_party_id": None, "adjuster_names": ["Bo Ek", "Bo Ek"]}, dry_run=False)
    record = await world.record(meeting_id)
    assert (record["place"], record["notes"], record["chair_party_id"], record["secretary_party_id"]) == ("Kontoret", None, world.anna, None)
    assert record["adjuster_party_ids"] == [world.bo]
    assert (await update_meeting(world.ctx, meeting_id, {"fiscal_period_id": None}, dry_run=False)).code == "CORPORATE_MEETING_FISCAL_PERIOD_REQUIRED"

  async def test_removes_the_kallelse_deadline_once_it_is_recorded_and_leaves_one_a_person_completed(self, world: MeetingWorld) -> None:
    meeting_id = await world.meeting()
    await update_meeting(world.ctx, meeting_id, {"place": "Kontoret"}, dry_run=False)
    assert await world.reminders(meeting_id) == {"kallelse": "2027-04-12", "handlingar": "2027-04-26", "protokoll": "2027-05-24"}
    await world.rows("UPDATE deadlines SET is_completed = true WHERE company_id = :c AND source_key LIKE '%handlingar' RETURNING id")
    await update_meeting(world.ctx, meeting_id, {"kallelse_date": "2027-04-01", "meeting_date": "2027-05-12"}, dry_run=False)
    assert await world.reminders(meeting_id) == {"handlingar": "2027-04-26", "protokoll": "2027-05-26"}
    # An extra stämma has no handlingar deadline: the open ones follow, the completed one stays as the person left it.
    await world.set(meeting_id, "kind = 'extra_stamma', kallelse_date = NULL")
    await update_meeting(world.ctx, meeting_id, {"place": "Digitalt"}, dry_run=False)
    assert (await world.reminders(meeting_id))["handlingar"] == "2027-04-26"


class TestHoldMeeting:
  async def _arsstamma(self, world: MeetingWorld, *, follows: bool = True) -> str:
    meeting_id = await world.meeting(meeting_date="2027-02-20")
    await world.decision(meeting_id, 1, "faststallande_rr_br", {"fiscal_period_id": world.period})
    await world.decision(meeting_id, 2, "resultatdisposition", {"follows_board_proposal": follows})
    return meeting_id

  async def _narrative(self, world: MeetingWorld) -> list[Any]:
    columns = "user_id, fiscal_period_id::text, agm_date::text, agm_disposition_outcome, agm_disposition_decision"
    return [tuple(r) for r in await world.rows(f"SELECT {columns} FROM arsredovisning_narratives WHERE company_id = :c")]

  async def test_refuses_a_meeting_whose_day_has_not_come(self, world: MeetingWorld) -> None:
    assert (await hold_meeting(world.ctx, await world.meeting(), dry_run=False)).code == "CORPORATE_MEETING_IN_FUTURE"

  async def test_holds_an_arsstamma_and_writes_the_agm_date_and_outcome_to_the_arsredovisning(self, world: MeetingWorld) -> None:
    meeting_id = await self._arsstamma(world)
    preview = (await hold_meeting(world.ctx, meeting_id, dry_run=True)).preview
    assert preview["agm"] == {"fiscal_period_id": world.period, "agm_date": "2027-02-20", "agm_disposition_outcome": "proposal_approved"}
    assert await self._narrative(world) == []
    outcome = await hold_meeting(world.ctx, meeting_id, dry_run=False)
    assert outcome.data == {"corporate_meeting_id": meeting_id, "status": "held", "sequence_number": None, "agm_recorded": True}
    record = await world.record(meeting_id)
    assert (record["status"], record["held_at"] is not None) == ("held", True)
    assert await self._narrative(world) == [(world.ctx.user_id, world.period, "2027-02-20", "proposal_approved", None)]
    assert await world.reminders(meeting_id) == {"protokoll": "2027-03-06"}
    assert (await hold_meeting(world.ctx, meeting_id, dry_run=False)).code == "CORPORATE_MEETING_ALREADY_HELD"

  async def test_keeps_the_rest_of_the_narrative_and_follows_a_changed_disposition(self, world: MeetingWorld) -> None:
    await world.rows(
      "INSERT INTO arsredovisning_narratives (company_id, fiscal_period_id, important_events) VALUES (:c, CAST(:p AS uuid), 'Ny kund') RETURNING id",
      p=world.period,
    )
    meeting_id = await self._arsstamma(world)
    await hold_meeting(world.ctx, meeting_id, dry_run=False)
    disposition = (await world.agenda(meeting_id))[1][1]
    change = {
      "corporate_meeting_id": meeting_id,
      "corporate_decision_id": disposition,
      "payload": {"follows_board_proposal": False},
      "text": "Allt balanseras.",
    }
    assert (await record_decision(world.ctx, change, dry_run=False)).ok
    assert [r[3:] for r in await self._narrative(world)] == [("alternative_decision", "Allt balanseras.")]
    [kept] = await world.rows("SELECT important_events FROM arsredovisning_narratives WHERE company_id = :c")
    assert kept.important_events == "Ny kund"

  async def test_holds_the_meeting_with_a_warning_when_the_arsredovisning_refuses(self, world: MeetingWorld) -> None:
    meeting_id = await self._arsstamma(world)
    await refuse_writes(world.session, "arsredovisning_narratives")
    outcome = await hold_meeting(world.ctx, meeting_id, dry_run=False)
    assert (outcome.ok, outcome.data["agm_recorded"], [w["code"] for w in outcome.warnings]) == (True, False, ["AGM_NOT_RECORDED"])
    assert (await world.record(meeting_id))["status"] == "held"
    assert await world.reminders(meeting_id) == {"protokoll": "2027-03-06"}

  async def test_numbers_board_minutes_and_asks_for_a_notice_when_the_board_changed(self, world: MeetingWorld) -> None:
    board = {"kind": "styrelsemote", "organ": "styrelse", "fiscal_period_id": None, "meeting_date": "2027-02-20"}
    await world.meeting(**board, status="held")
    meeting_id = await world.meeting(**board)
    await world.decision(meeting_id, 1, "val_styrelse", {"members": [{"party_id": world.bo, "name": "Bo Ek", "role": "styrelseledamot"}]})
    preview = (await hold_meeting(world.ctx, meeting_id, dry_run=True)).preview
    assert preview["sequence_number"] == 2
    assert [(e["action"], e["name"], e["date"]) for e in preview["role_changes_on_signing"]] == [
      ("add", "Bo Ek", "2027-02-20"),
      ("end", "Anna Ek", "2027-02-19"),
    ]
    assert (await hold_meeting(world.ctx, meeting_id, dry_run=False)).data["sequence_number"] == 2
    assert set(await world.reminders(meeting_id)) == {"bolagsverket"}

  async def test_the_meeting_stands_when_its_deadlines_are_refused(self, world: MeetingWorld) -> None:
    meeting_id = await self._arsstamma(world)
    await refuse_writes(world.session, "deadlines")
    assert (await hold_meeting(world.ctx, meeting_id, dry_run=False)).ok
    assert await world.reminders(meeting_id) == {}


class TestDeleteMeeting:
  async def test_keeps_a_held_meeting(self, world: MeetingWorld) -> None:
    assert (await delete_meeting(world.ctx, await world.meeting(status="held"))).code == "CORPORATE_MEETING_NOT_DRAFT"

  async def test_deletes_a_draft_with_its_decisions_and_open_deadlines(self, world: MeetingWorld) -> None:
    meeting_id = await world.meeting()
    await world.decision(meeting_id, 1, "ovrigt")
    await update_meeting(world.ctx, meeting_id, {"place": "Kontoret"}, dry_run=False)
    await world.rows("UPDATE deadlines SET is_completed = true WHERE company_id = :c AND source_key LIKE '%handlingar' RETURNING id")
    assert (await delete_meeting(world.ctx, meeting_id)).data == {"corporate_meeting_id": meeting_id}
    assert await load_meeting_records(world.session, world.ctx.company_id) == []
    assert await world.agenda(meeting_id) == []
    assert set(await world.reminders(meeting_id)) == {"handlingar"}
    assert (await delete_meeting(world.ctx, meeting_id)).code == "CORPORATE_MEETING_NOT_FOUND"


class TestLoadDecision:
  async def test_answers_a_decision_with_its_meeting_and_validated_terms_final_once_signed(self, world: MeetingWorld) -> None:
    meeting_id = await world.meeting()
    decision_id = await world.decision(meeting_id, 10, "utdelning", {**DIVIDEND, "payment_date": "2027-05-31"})
    draft = await load_decision(world.ctx, decision_id)
    assert draft is not None
    assert draft["final"] is False
    await world.set(meeting_id, "status = 'held', held_at = now()")
    await world.set(meeting_id, "status = 'signed', signed_at = now()")
    assert await load_decision(world.ctx, decision_id) == {
      "corporate_decision_id": decision_id,
      "corporate_meeting_id": meeting_id,
      "meeting_kind": "arsstamma",
      "meeting_organ": "bolagsstamma",
      "meeting_date": "2027-05-10",
      "meeting_status": "signed",
      "final": True,
      "item_number": 10,
      "kind": "utdelning",
      "title": "utdelning",
      "outcome": "bifallen",
      "payload": {**DIVIDEND, "payment_date": "2027-05-31"},
      "fiscal_period_id": world.period,
    }

  async def test_answers_none_for_another_companys_decision(self, world: MeetingWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    decision_id = await world.decision(await world.meeting(), 1, "ovrigt")
    other = await meeting_world(world.session, monkeypatch)
    assert await load_decision(other.ctx, decision_id) is None
