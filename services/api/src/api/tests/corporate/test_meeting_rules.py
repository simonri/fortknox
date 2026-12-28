"""Port of src/lib/bolaget/meetings/__tests__/rules.test.ts (25): what needs no database of a meeting. Random cases against Accounted are in
tests/parity/corporate/test_parity_corporate_api03_meetings.py."""

import json
import re
from typing import Any, cast

from api.corporate.meetings.minutes_pdf_data import build_minutes_pdf_data, minutes_filename
from api.corporate.meetings.minutes_text import MinutesTextContext, decision_text
from api.corporate.meetings.payloads import parse_decision_payload
from api.corporate.meetings.rules import (
  DecisionShape,
  MeetingShape,
  RoleShape,
  board_after_election,
  dividend_per_share,
  justerare_state,
  kallelse_window,
  meeting_deadlines,
  meeting_warnings,
  minutes_signers,
  plan_role_effects,
)
from api.corporate.meetings.store import agm_fields, default_item_number, renumber
from api.corporate.meetings.template import ArsstammaTemplateInput, build_arsstamma_template, build_procedural_template
from api.corporate.meetings.types import DecisionRecord, MeetingRecord

ANNA = "11111111-1111-4111-8111-111111111111"
BO = "22222222-2222-4222-8222-222222222222"
CARL = "33333333-3333-4333-8333-333333333333"
FP = "44444444-4444-4444-8444-444444444444"


def _holder(party_id: str, name: str, shares: int) -> dict[str, Any]:
  return {"party_id": party_id, "name": name, "kind": "person", "shares": shares, "votes": shares, "present": True, "proxy_name": None}


def _voting_list(*holders: dict[str, Any]) -> dict[str, Any]:
  return {"as_of": "2027-05-10", "total_shares": 1000, "total_votes": 1000, "holders": list(holders)}


def stamma(**over: Any) -> MeetingShape:
  meeting = {
    "id": "m1",
    "kind": "arsstamma",
    "organ": "bolagsstamma",
    "status": "draft",
    "meeting_date": "2027-05-10",
    "held_at": None,
    "chair_party_id": ANNA,
    "secretary_party_id": ANNA,
    "adjuster_party_ids": [],
    "kallelse_date": None,
    "attendees": [],
    "voting_list": _voting_list(_holder(ANNA, "Anna Ek", 1000)),
    **over,
  }
  return cast(MeetingShape, meeting)


def _attendees(*, carl: bool) -> list[dict[str, Any]]:
  people = ((ANNA, "Anna Ek", True), (BO, "Bo Ek", True), (CARL, "Carl Ek", carl))
  return [{"party_id": party_id, "name": name, "capacity": "styrelseledamot", "present": present} for party_id, name, present in people]


def board(**over: Any) -> MeetingShape:
  defaults = {"kind": "styrelsemote", "organ": "styrelse", "voting_list": {}, "secretary_party_id": BO, "attendees": _attendees(carl=False)}
  return stamma(**{**defaults, **over})


def decision(kind: str, payload: dict[str, Any], outcome: str = "bifallen") -> DecisionShape:
  return cast(DecisionShape, {"id": "d1", "kind": kind, "outcome": outcome, "payload": payload})


class TestDecisionPayloads:
  def test_validates_each_kind_strictly_and_fills_defaults(self) -> None:
    dividend = {"amount_per_share": 50, "share_count": 1000, "total_amount": 50_000}
    ok = parse_decision_payload("utdelning", {**dividend, "payment_date": "2027-05-31"})
    assert ok.ok
    assert (ok.payload["amount_per_share"], ok.payload["payment_date"]) == (50, "2027-05-31")
    assert not parse_decision_payload("utdelning", {**dividend, "personnummer": "198001011234"}).ok
    missing = parse_decision_payload("nyemission", {"share_count": 10})
    assert not missing.ok
    assert [i["field"] for i in missing.issues] == ["price_per_share"]
    assert parse_decision_payload("val_revisor", {"auditors": []}).payload["no_auditor"] is False
    assert parse_decision_payload("resultatdisposition", {}).payload["follows_board_proposal"] is True
    assert not parse_decision_payload("val_styrelse", {"members": [{"name": "Bo", "role": "vd"}]}).ok


class TestJusteringAndSigners:
  def test_needs_no_justerare_when_the_chair_and_the_protokollforare_hold_every_share(self) -> None:
    """ABL 7:48."""
    assert justerare_state(stamma(), 1) == "not_needed_holds_all_shares"
    two = _voting_list(_holder(ANNA, "Anna Ek", 600), _holder(BO, "Bo Ek", 400))
    assert justerare_state(stamma(voting_list=two), 1) == "missing"
    assert justerare_state(stamma(voting_list=two, adjuster_party_ids=[BO]), 1) == "named"

  def test_lets_the_board_members_present_justera_a_board_meeting_with_several_members(self) -> None:
    """ABL 8:24. Anna chairs and Bo keeps the minutes: another member present justerar too."""
    assert justerare_state(board(), 3) == "missing"
    assert justerare_state(board(attendees=_attendees(carl=True)), 3) == "covered_by_board_signatures"
    assert justerare_state(board(attendees=[]), 1) == "not_needed_single_member_board"
    assert justerare_state(board(attendees=[]), 3) == "missing"

  def test_has_the_protokollforare_chair_and_justerare_sign_a_stamma_each_once(self) -> None:
    assert minutes_signers(stamma(adjuster_party_ids=[BO]), []) == [
      {"party_id": ANNA, "role_label": "Protokollförare och Ordförande"},
      {"party_id": BO, "role_label": "Justerare"},
    ]

  def test_has_every_board_member_present_sign_board_minutes(self) -> None:
    assert [s["party_id"] for s in minutes_signers(board(), [])] == [BO, ANNA]

  def test_has_every_shareholder_or_every_board_member_sign_per_capsulam(self) -> None:
    owner = minutes_signers(stamma(kind="per_capsulam"), [])
    assert owner == [{"party_id": ANNA, "role_label": "Aktieägare"}]
    in_office = [{"party_id": ANNA, "role": "styrelseordforande"}, {"party_id": BO, "role": "styrelseledamot"}]
    assert minutes_signers(stamma(kind="per_capsulam", organ="styrelse", voting_list={}), in_office) == [
      {"party_id": ANNA, "role_label": "Styrelseordförande"},
      {"party_id": BO, "role_label": "Styrelseledamot"},
    ]


def _role(role_id: str, party_id: str, role: str, name: str, valid_from: str = "2020-01-10", valid_to: str | None = None) -> RoleShape:
  return cast(RoleShape, {"id": role_id, "party_id": party_id, "role": role, "valid_from": valid_from, "valid_to": valid_to, "name": name})


ROLES = [
  _role("r1", ANNA, "styrelseledamot", "Anna Ek"),
  _role("r2", BO, "styrelsesuppleant", "Bo Ek"),
  _role("r3", CARL, "revisor", "Exempel Revision AB"),
  _role("r4", CARL, "styrelseledamot", "Carl", "2019-01-01", "2019-12-31"),
]


class TestElectionsChangeTheRoles:
  def test_keeps_the_re_elected_adds_the_new_from_the_meeting_day_and_ends_the_rest_the_day_before(self) -> None:
    members = [{"party_id": ANNA, "name": "Anna Ek", "role": "styrelseledamot"}, {"name": "Dora Ny", "role": "styrelsesuppleant"}]
    effects = plan_role_effects([decision("val_styrelse", {"members": members})], ROLES, "2027-05-10")
    assert [(e["action"], e["role"], e["party_id"], e["name"], e["date"], e["company_role_id"]) for e in effects] == [
      ("keep", "styrelseledamot", ANNA, "Anna Ek", "2027-05-10", "r1"),
      ("add", "styrelsesuppleant", None, "Dora Ny", "2027-05-10", None),
      ("end", "styrelsesuppleant", BO, "Bo Ek", "2027-05-09", "r2"),
    ]
    assert board_after_election(effects) == {"members": 1, "suppleants": 1}

  def test_matches_an_election_by_name_when_it_names_no_party_and_leaves_the_revisor_alone(self) -> None:
    members = [{"name": "anna ek", "role": "styrelseledamot"}, {"name": "Bo Ek", "role": "styrelsesuppleant"}]
    effects = plan_role_effects([decision("val_styrelse", {"members": members})], ROLES, "2027-05-10")
    assert [e["action"] for e in effects] == ["keep", "keep"]

  def test_changes_nothing_for_a_rejected_or_tabled_election(self) -> None:
    for outcome in ("avslagen", "bordlagd"):
      assert plan_role_effects([decision("val_styrelse", {"members": []}, outcome)], ROLES, "2027-05-10") == []

  def test_replaces_the_revisor_on_a_new_auditor_election(self) -> None:
    auditors = [{"name": "Ny Revision AB", "kind": "company", "org_number": "5560000000", "role": "revisor"}]
    effects = plan_role_effects([decision("val_revisor", {"auditors": auditors})], ROLES, "2027-05-10")
    assert [(e["action"], e["name"], e["role"]) for e in effects] == [("add", "Ny Revision AB", "revisor"), ("end", "Exempel Revision AB", "revisor")]


class TestDeadlines:
  def test_raises_the_kallelse_handlingar_and_minutes_deadlines_for_a_planned_arsstamma(self) -> None:
    drafts = meeting_deadlines(stamma(), [], "2027-03-01", roles_changed=False)
    assert [(d.key, d.due_on) for d in drafts] == [("kallelse", "2027-04-12"), ("handlingar", "2027-04-26"), ("protokoll", "2027-05-24")]

  def test_gives_an_extra_stamma_two_weeks_for_kallelse_four_when_it_amends_the_bolagsordning(self) -> None:
    """ABL 7:18-20."""
    expected = {"earliest": "2027-03-29", "latest": "2027-04-26", "weeks": 2}
    assert kallelse_window("extra_stamma", "2027-05-10", amends_bolagsordning=False) == expected
    assert kallelse_window("extra_stamma", "2027-05-10", amends_bolagsordning=True)["latest"] == "2027-04-12"

  def test_drops_the_kallelse_once_it_is_recorded_and_the_minutes_deadline_once_signed(self) -> None:
    recorded = meeting_deadlines(stamma(kallelse_date="2027-04-01"), [], "2027-03-01", roles_changed=False)
    assert [d.key for d in recorded] == ["handlingar", "protokoll"]
    assert meeting_deadlines(stamma(status="signed", held_at="2027-05-10T10:00:00Z"), [], "2027-05-11", roles_changed=False) == []

  def test_asks_for_a_bolagsverket_notice_at_once_after_a_held_meeting_changed_the_board(self) -> None:
    """ABL 8:44."""
    [draft] = meeting_deadlines(board(status="held", held_at="2027-05-12T08:00:00Z"), [], "2027-05-12", roles_changed=True)
    assert (draft.key, draft.due_on, draft.priority) == ("bolagsverket", "2027-05-12", "critical")
    assert "verksamt.se" in draft.notes


class TestWarnings:
  def test_warns_about_a_dividend_without_betalningsdag_and_a_total_that_does_not_add_up(self) -> None:
    dividend = decision("utdelning", {"amount_per_share": 33.33, "share_count": 3, "total_amount": 100})
    warnings = meeting_warnings(stamma(), [dividend], board_size=1, board_after=None)
    assert [w["code"] for w in warnings] == ["DIVIDEND_PAYMENT_DATE_MISSING", "DIVIDEND_TOTAL_MISMATCH"]

  def test_notes_per_capsulam_has_no_abl_rule_a_small_board_needs_a_suppleant_and_stamma_decisions_at_the_board(self) -> None:
    adoption = decision("faststallande_rr_br", {})
    warnings = meeting_warnings(board(attendees=_attendees(carl=True)), [adoption], board_size=3, board_after={"members": 2, "suppleants": 0})
    assert [w["code"] for w in warnings] == ["STAMMA_DECISION_AT_BOARD", "BOARD_NEEDS_SUPPLEANT"]
    per_capsulam = meeting_warnings(stamma(kind="per_capsulam"), [], board_size=1, board_after=None)
    assert "PER_CAPSULAM_ALL_SHAREHOLDERS" in [w["code"] for w in per_capsulam]

  def test_splits_a_dividend_per_share_in_ore(self) -> None:
    assert dividend_per_share(50_000, 1000) == {"per_share": 50, "exact": True}
    split = dividend_per_share(100, 3)
    assert (str(split["per_share"]), split["exact"]) == ("33.33", False)


PERIOD = {"id": FP, "period_start": "2026-01-01", "period_end": "2026-12-31"}


def _template_input(**over: Any) -> ArsstammaTemplateInput:
  empty: dict[str, Any] = {"fiscal_period": PERIOD, "annual_report": None, "board": [], "auditors": [], "discharge": [], "total_shares": 0}
  return cast(ArsstammaTemplateInput, {**empty, **over})


class TestTheArsstammaTemplate:
  def test_prefills_adoption_disposition_dividend_discharge_fees_and_re_election(self) -> None:
    """ABL 7:11."""
    members = [{"party_id": ANNA, "name": "Anna Ek", "role": "styrelseledamot"}, {"party_id": BO, "name": "Bo Ek", "role": "styrelsesuppleant"}]
    agenda = build_arsstamma_template(
      _template_input(
        annual_report={
          "version_id": "55555555-5555-4555-8555-555555555555",
          "resultatdisposition": "Styrelsen föreslår utdelning.",
          "proposed_dividend": 50_000,
          "amounts": {"total": 300_000, "carried_forward": 250_000},
        },
        board=members,
        discharge=[{"party_id": ANNA, "name": "Anna Ek", "roles": ["styrelseledamot", "vd"]}],
        total_shares=1000,
      )
    )
    kinds = ["faststallande_rr_br", "resultatdisposition", "utdelning", "ansvarsfrihet", "arvoden", "val_styrelse", "ovrigt"]
    assert [d["kind"] for d in agenda] == ["ovrigt"] * 7 + kinds
    terms = {d["kind"]: d["payload"] for d in agenda}
    dividend = {"amount_per_share": 50, "share_count": 1000, "total_amount": 50_000, "payment_date": None, "fiscal_period_id": FP}
    assert terms["utdelning"].items() >= dividend.items()
    assert terms["resultatdisposition"].items() >= {"available_amount": 300_000, "dividend_total": 50_000, "carried_forward": 250_000}.items()
    assert terms["val_styrelse"]["members"] == members
    for d in agenda:
      assert parse_decision_payload(d["kind"], d["payload"]).ok, d["kind"]

  def test_has_no_dividend_paragraph_without_a_proposed_dividend_and_procedural_items_only_elsewhere(self) -> None:
    auditor = {"party_id": CARL, "name": "Exempel Revision AB", "kind": "company", "org_number": "5560000000", "role": "revisor"}
    kinds = [d["kind"] for d in build_arsstamma_template(_template_input(auditors=[auditor]))]
    assert "utdelning" not in kinds
    assert "val_revisor" in kinds
    assert build_procedural_template("per_capsulam", "bolagsstamma") == []
    topics = [d["payload"]["topic"] for d in build_procedural_template("styrelsemote", "styrelse")]
    assert topics == ["oppnande", "val_justerare", "dagordning", "avslutande"]


CONTEXT: MinutesTextContext = {
  "kind": "arsstamma",
  "organ": "bolagsstamma",
  "meeting_date": "2027-05-10",
  "kallelse_date": "2027-04-08",
  "kallelse_method": "e-post",
  "chair_name": "Anna Ek",
  "secretary_name": "Anna Ek",
  "adjuster_names": [],
  "justering": "not_needed_holds_all_shares",
  "fiscal_period": {"period_start": "2026-01-01", "period_end": "2026-12-31"},
  "has_auditor": False,
}


class TestMinutesText:
  def test_composes_each_paragraph_from_its_terms_and_a_written_text_wins(self) -> None:
    def written(kind: str, payload: dict[str, Any], outcome: str = "bifallen", own: str | None = None) -> str:
      return decision_text({"kind": kind, "payload": payload, "outcome": outcome, "text": own}, CONTEXT)

    year = "räkenskapsåret 2026-01-01 till 2026-12-31"
    assert written("faststallande_rr_br", {}) == f"Stämman fastställde resultaträkningen och balansräkningen för {year}."
    dividend = {"amount_per_share": 50, "share_count": 1000, "total_amount": 50_000, "payment_date": "2027-05-31"}
    assert "Betalningsdag är 2027-05-31." in written("utdelning", dividend)
    members = [{"name": "Anna Ek", "role": "styrelseledamot"}, {"name": "Bo Ek", "role": "styrelsesuppleant"}]
    term = "intill slutet av nästa årsstämma"
    assert written("val_styrelse", {"members": members, "term": term}) == (
      f"Till styrelseledamot valdes Anna Ek för tiden {term}. Till styrelsesuppleant valdes Bo Ek för tiden {term}."
    )
    assert "7 kap. 48 §" in written("ovrigt", {"topic": "val_justerare"})
    assert written("ovrigt", {"topic": "kallelse"}) == "Stämman förklarades behörigen sammankallad. Kallelse skedde 2027-04-08 genom e-post."
    persons = [{"name": "Anna Ek", "granted": True}, {"name": "Bo Ek", "granted": False}]
    assert written("ansvarsfrihet", {"persons": persons}) == (
      f"Stämman beviljade Anna Ek ansvarsfrihet för förvaltningen under {year}. Stämman beviljade inte Bo Ek ansvarsfrihet."
    )
    assert written("nyemission", {"share_count": 10, "price_per_share": 100}, "bordlagd") == "Frågan bordlades."
    assert written("ovrigt", {}, "bifallen", "Egen text.") == "Egen text."


class TestTheAgmFieldsOnTheArsredovisning:
  ADOPTED: Any = (
    {"kind": "faststallande_rr_br", "outcome": "bifallen", "payload": {}, "text": None},
    {"kind": "resultatdisposition", "outcome": "bifallen", "payload": {"follows_board_proposal": False}, "text": "Hela resultatet balanseras."},
  )

  def _fields(self, decisions: Any, **over: Any) -> Any:
    meeting = {**stamma(status="held", held_at="2027-05-10T10:00:00Z"), "fiscal_period_id": FP, "kallelse_method": None, **over}
    return agm_fields(cast(MeetingRecord, meeting), cast(list[DecisionRecord], list(decisions)))

  def test_records_the_date_and_an_alternative_disposition_once_held_and_adopted(self) -> None:
    assert self._fields(self.ADOPTED) == {
      "fiscal_period_id": FP,
      "agm_date": "2027-05-10",
      "agm_disposition_outcome": "alternative_decision",
      "agm_disposition_decision": "Hela resultatet balanseras.",
    }

  def test_records_nothing_for_a_draft_a_board_meeting_or_a_stamma_that_did_not_adopt_the_accounts(self) -> None:
    assert self._fields(self.ADOPTED, status="draft") is None
    assert self._fields(self.ADOPTED, kind="extra_stamma") is None
    assert self._fields([{**self.ADOPTED[0], "outcome": "bordlagd"}]) is None


class TestParagraphNumbering:
  def test_moves_a_paragraph_to_its_place_and_numbers_every_paragraph(self) -> None:
    rows = [{"id": "a", "item_number": 1}, {"id": "b", "item_number": 2}, {"id": "c", "item_number": 3}]
    assert list(renumber(rows, "c", 1).items()) == [("c", 1), ("a", 2), ("b", 3)]
    assert renumber([rows[0], rows[2]], None, None) == {"a": 1, "c": 2}

  def test_places_a_new_paragraph_before_the_closing_item(self) -> None:
    opening = {"kind": "ovrigt", "payload": {"topic": "oppnande"}, "item_number": 1}
    closing = {"kind": "ovrigt", "payload": {"topic": "avslutande"}, "item_number": 2}
    assert default_item_number([opening, closing]) == 2
    assert default_item_number([{"kind": "utdelning", "payload": {}, "item_number": 4}]) == 5
    assert default_item_number([]) == 1


class TestTheMinutesPdfContent:
  def test_numbers_board_minutes_lists_who_was_there_and_records_the_vote_and_the_reservation(self) -> None:
    view = {
      "kind": "styrelsemote",
      "organ": "styrelse",
      "sequence_number": 4,
      "meeting_date": "2027-03-01",
      "meeting_time": "10:00",
      "place": "Kontoret",
      "is_digital": False,
      "chair": {"party_id": ANNA, "name": "Anna Ek"},
      "secretary": {"party_id": BO, "name": "Bo Ek"},
      "adjusters": [],
      "voting_list": None,
      "present": None,
      "attendees": [
        {"party_id": ANNA, "name": "Anna Ek", "capacity": "styrelseledamot", "present": True},
        {"party_id": CARL, "name": "Carl Ek", "capacity": "styrelseledamot", "present": False},
      ],
      "decisions": [
        {
          "item_number": 1,
          "title": "Mötets öppnande",
          "text_rendered": "Mötet öppnades av Anna Ek.",
          "outcome": "bifallen",
          "votes_for": 2,
          "votes_against": 1,
          "votes_abstained": None,
          "reservations": "Carl Ek reserverade sig.",
        }
      ],
      "signers": [{"party_id": BO, "name": "Bo Ek", "role_label": "Protokollförare", "has_email": True}],
    }
    data = build_minutes_pdf_data(view, {"name": "Test AB", "org_number": "5561234567"}, "2027-03-02")
    assert (data["title"], data["heading"]) == ("Protokoll nr 4", "Protokoll fört vid styrelsemöte i Test AB")
    assert (data["present"], data["absent"]) == (["Anna Ek, styrelseledamot"], ["Carl Ek, styrelseledamot"])
    [paragraph] = data["paragraphs"]
    assert paragraph["number"] == 1
    assert paragraph["votes"] == "Omröstning: 2 röster för, 1 emot. Förslaget bifölls."
    assert paragraph["reservations"] == "Reservation: Carl Ek reserverade sig."
    assert data["aktiebok_appendix"] is False
    assert not re.search(r"\d{8}-?\d{4}", json.dumps(data))
    assert minutes_filename(view) == "Protokoll_styrelsemote_nr_4_2027-03-01.pdf"
