"""What signed minutes do to the roles, the meeting services' failures and the minutes file (corporate.api.02 part 2). The three
applyRegisterEffects cases of src/lib/bolaget/meetings/__tests__/services.test.ts are ported here with their subject; the roles service
(corporate.api.05) and parse_decision_payload (corporate.api.02 part 3) answer what the TS did. The plan itself, the sentences and the
content of the minutes are pinned by tests/parity/corporate/test_parity_corporate_api02_minutes.py."""

from typing import Any, cast
from uuid import UUID, uuid4

import pypdfium2
import pytest
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.corporate import roles as company_roles
from api.corporate import service
from api.corporate.meetings import payloads
from api.corporate.meetings.effects import apply_register_effects
from api.corporate.meetings.errors import MeetingError, meeting_failure
from api.corporate.meetings.minutes_pdf import render_minutes_pdf
from api.corporate.meetings.minutes_pdf_data import MinutesPdfData
from api.corporate.meetings.payloads import PayloadCheck
from api.corporate.meetings.rules import DecisionShape
from api.corporate.people import PartyRefError
from api.tests.corporate.conftest import done, refused
from api.tests.fixtures.pg import seed_company
from api.tests.parity.conftest import load_parity
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

ANNA, BO = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
MEETING = {"id": "66666666-6666-4666-8666-666666666666", "kind": "arsstamma", "meeting_date": "2027-05-10"}
ANNA_ON_THE_BOARD = {
  "id": "r1",
  "party_id": ANNA,
  "role": "styrelseledamot",
  "valid_from": "2020-01-10",
  "valid_to": None,
  "decision_id": None,
  "details": {},
  "party": {"name": "Anna Ek"},
}


def election(*members: dict[str, Any]) -> list[DecisionShape]:
  return [{"id": "d1", "kind": "val_styrelse", "outcome": "bifallen", "payload": {"members": list(members)}}]


BO_ELECTED = election({"party_id": BO, "name": "Bo Ek", "role": "styrelseledamot"})


class Roles:
  def __init__(self) -> None:
    self.ends = done({"company_role_id": "r1", "valid_to": "2027-05-09"})
    self.adds = done({"company_role_id": "r9"}, created=True)
    self.calls: list[tuple[str, Any]] = []


@pytest.fixture
def roles(monkeypatch: pytest.MonkeyPatch) -> Roles:
  roles = Roles()

  async def load_roles(_ctx: Any, as_of: str | None = None) -> Any:
    roles.calls.append(("load", as_of))
    return {"roles": [ANNA_ON_THE_BOARD]}

  async def end_company_role(_ctx: Any, input_: Any, *, dry_run: bool) -> OperationOutcome:
    assert not dry_run
    roles.calls.append(("end", input_))
    return roles.ends

  async def add_company_role(_ctx: Any, input_: Any, *, dry_run: bool) -> OperationOutcome:
    assert not dry_run
    roles.calls.append(("add", input_))
    return roles.adds

  monkeypatch.setattr(service, "load_roles", load_roles)
  monkeypatch.setattr(company_roles, "end_company_role", end_company_role)
  monkeypatch.setattr(company_roles, "add_company_role", add_company_role)
  monkeypatch.setattr(payloads, "parse_decision_payload", lambda _kind, payload: PayloadCheck(ok=True, payload=payload))
  return roles


CTX = OperationContext(session=cast(Any, None), company_id=UUID(ANNA), user_id=UUID(BO), log=structlog.get_logger())


@pytest.mark.asyncio
class TestApplyRegisterEffects:
  async def test_ends_the_departing_member_the_day_before_and_adds_the_elected_one_from_the_meeting_day_both_carrying_the_decision(self, roles: Roles) -> None:
    outcome = await apply_register_effects(CTX, MEETING, BO_ELECTED)
    assert (outcome.ok, outcome.data, outcome.warnings) == (True, {"added": ["r9"], "ended": ["r1"]}, [])
    assert roles.calls == [
      ("load", "2027-05-10"),
      ("end", {"company_role_id": "r1", "valid_to": "2027-05-09", "reason": "Årsstämma 2027-05-10", "decision_id": "d1"}),
      (
        "add",
        {
          "party": {"party_id": BO},
          "role": "styrelseledamot",
          "valid_from": "2027-05-10",
          "source": "decision",
          "decision_id": "d1",
          "details": {"meeting_id": MEETING["id"]},
        },
      ),
    ]

  async def test_stops_at_a_refusal_so_the_minutes_stay_unsigned(self, roles: Roles) -> None:
    roles.adds = refused("BOLAGET_PARTY_NOT_FOUND")
    outcome = await apply_register_effects(CTX, MEETING, BO_ELECTED)
    assert (outcome.ok, outcome.code) == (False, "BOLAGET_PARTY_NOT_FOUND")
    roles.calls, roles.ends = [], refused("BOLAGET_DATES_INVALID")
    outcome = await apply_register_effects(CTX, MEETING, BO_ELECTED)
    assert (outcome.ok, outcome.code) == (False, "BOLAGET_DATES_INVALID")
    assert [call for call, _ in roles.calls] == ["load", "end"]

  async def test_does_nothing_without_an_adopted_election(self, roles: Roles) -> None:
    rejected: DecisionShape = {**BO_ELECTED[0], "outcome": "avslagen"}
    for decisions in ([], [rejected]):
      outcome = await apply_register_effects(CTX, MEETING, decisions)
      assert (outcome.ok, outcome.data, outcome.warnings) == (True, {"added": [], "ended": []}, [])
    assert roles.calls == []

  async def test_goes_on_past_a_role_already_ended_and_warns_of_one_already_held(self, roles: Roles) -> None:
    roles.ends, roles.adds = refused("COMPANY_ROLE_ALREADY_ENDED"), refused("COMPANY_ROLE_DUPLICATE")
    outcome = await apply_register_effects(CTX, MEETING, election({"name": "Dora Ny", "role": "styrelsesuppleant"}))
    assert (outcome.ok, outcome.data) == (True, {"added": [], "ended": []})
    assert outcome.warnings == [
      {
        "code": "COMPANY_ROLE_DUPLICATE",
        "message_sv": "Dora Ny har redan rollen styrelsesuppleant; ingen ny rad lades till.",
        "message_en": "Dora Ny already holds the role styrelsesuppleant; no new row was added.",
      }
    ]
    assert roles.calls[-1][1]["party"] == {"name": "Dora Ny", "kind": "person", "org_number": None}


class TestMeetingFailure:
  def test_answers_the_code_with_the_sentence_and_the_details_only_when_there_are_any(self) -> None:
    plain = meeting_failure(MeetingError("CORPORATE_MEETING_LOCKED"))
    assert (plain.ok, plain.code, plain.message_sv, plain.details) == (False, "CORPORATE_MEETING_LOCKED", None, None)
    told = meeting_failure(MeetingError("CORPORATE_DECISION_PAYLOAD_INVALID", "Villkoren stämmer inte.", {"issues": []}))
    assert (told.code, told.message_sv, told.details) == ("CORPORATE_DECISION_PAYLOAD_INVALID", "Villkoren stämmer inte.", {"issues": []})

  def test_leaves_the_rest_to_the_registers_translation(self) -> None:
    assert meeting_failure(PartyRefError("BOLAGET_PARTY_INVALID", "Ange ordföranden.")).message_sv == "Ange ordföranden."
    assert meeting_failure(ValueError("boom")).code == "UNKNOWN_ERROR"

  @pytest.mark.asyncio
  async def test_reads_the_code_the_database_raised(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    sql = text("INSERT INTO corporate_decisions (company_id, meeting_id, item_number, kind, title) VALUES (:c, :m, 1, 'ovrigt', 'Val')")
    with pytest.raises(DBAPIError) as raised:
      async with session.begin_nested():
        await session.execute(sql, {"c": seeded.company_id, "m": uuid4()})
    assert meeting_failure(raised.value).code == "CORPORATE_MEETING_NOT_FOUND"


def _text(page: Any) -> str:
  return " ".join(page.get_textpage().get_text_range().split())


@pytest.mark.asyncio
async def test_the_minutes_file_has_its_header_and_page_count_on_every_page_and_the_voting_list_on_its_own() -> None:
  recorded = load_parity("corporate/minutes_minutes.expected.json.gz").cases
  with_list = next(c.result["data"] for c in recorded if c.result["data"]["voting_list"] and c.result["data"]["company"]["name"] == "Test AB")
  paragraph = {"title": "Val", "text": "Rad ett.\n" * 12, "votes": None, "reservations": None}
  data = cast(MinutesPdfData, {**with_list, "title": "Protokoll nr 4", "paragraphs": [{"number": n, **paragraph} for n in range(1, 9)]})
  pages = [_text(page) for page in pypdfium2.PdfDocument(await render_minutes_pdf(data))]
  assert len(pages) >= 3
  for number, page in enumerate(pages, 1):
    assert f"Sida {number} av {len(pages)}" in page
    assert "Utskriven 2027-05-11" in page
    assert data["company_line"] in page
  assert [n for n in range(1, 9) if any(f"§ {n} Val" in page for page in pages[:-1])] == list(range(1, 9))
  assert "Bilaga 1: Röstlängd" in pages[-1]
  assert ["Protokoll nr 4, bilaga 1" in page for page in pages] == [False] * (len(pages) - 1) + [True]
