"""Port of src/app/api/bolaget/__tests__/routes.test.ts (30): the aktiebok, the people, the roles and verkliga huvudmän."""

import re
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.corporate import beneficial_owners, people, register_endpoints, register_state, roles, share_register
from api.corporate import service as corporate
from api.models.user import User
from api.settings import settings
from api.tests.bookkeeping.conftest import anonymous, answers, error_code
from api.tests.corporate.conftest import done, outside_the_rollout, preview, refused, status
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ANNA = "11111111-1111-4111-8111-111111111111"
REGISTER = "/bolaget/share-register"
EVENTS = f"{REGISTER}/events"
SETUP = f"{REGISTER}/setup"
PERSON = f"/bolaget/people/{ANNA}"
ROLES_VIEW = {"as_of": "2026-10-29", "signatory_rule": None, "roles": [], "signatory_rules": [], "board": [], "ceo": None}
ANNA_ROW: dict[str, Any] = {
  "party_id": ANNA,
  "name": "Anna Ek",
  "kind": "person",
  "org_number": None,
  "personnummer_masked": "XXXXXXXX-1234",
  "foreign_id_masked": None,
  "birth_date": None,
  "address": None,
  "email": None,
}


def register_data() -> dict[str, Any]:
  event = dict.fromkeys(
    [
      "to_share_class_id",
      "from_party_id",
      "transfer_reason",
      "price_total",
      "ratio",
      "aktiebrev_number",
      "aktiebrev_action",
      "counterparty_party_id",
      "note_status",
      "corrects_event_id",
      "registered_on",
      "decision_id",
      "document_id",
      "journal_entry_id",
      "note",
    ]
  )
  events = [
    {
      **event,
      "id": "e1",
      "event_number": 1,
      "event_date": "2020-01-10",
      "kind": "bildande",
      "share_class_id": "A",
      "to_party_id": ANNA,
      "range_start": 1,
      "range_end": 100,
      "created_at": "2020-01-10T10:00:00Z",
    }
  ]
  conditions = dict.fromkeys(["forbehall_samtycke", "forbehall_forkop", "forbehall_hembud", "forbehall_omvandling", "forbehall_inlosen"], False)
  classes = [{"id": "A", "code": "A", "name": None, "votes_per_share": 1, **conditions, "forbehall_text": None, "bolagsordning_reference": None}]
  replay = register_state.replay_share_register(events)
  return {
    "as_of": "2026-10-29",
    "is_avstamningsbolag": False,
    "setup_completed_at": None,
    "classes": classes,
    "events": events,
    "replay": replay,
    "summary": getattr(register_state, "summarize_holdings")(replay["ranges"], classes),  # noqa: B009 (corporate.domain ports it)
    "parties": {ANNA: ANNA_ROW},
    "reconciliation": {"status": "match", "register_shares": 100, "settings_shares": 100, "aktiekapital": 25000, "kvotvarde": 250},
    "note_problems": [],
  }


class TestShareRegister:
  @pytest.fixture
  def views(self, monkeypatch: pytest.MonkeyPatch) -> None:
    """The pure views over the register, not ported yet, answering nothing."""
    for name in ("share_register_view", "share_events_view", "roles_view"):
      monkeypatch.setattr(register_endpoints.view, name, lambda *_args: {})

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    loaded = answers(monkeypatch, share_register, "load_share_register_data")
    assert (await anonymous(app, "GET", REGISTER)).status_code == 401
    assert loaded == []

  async def test_answers_404_outside_the_rollout_and_409_for_a_form_without_an_aktiebok(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await make_company(session, user, entity_type="enskild_firma")
    assert (await client.get(REGISTER)).status_code == 409
    outside_the_rollout(monkeypatch)
    off = await client.get(REGISTER)
    assert off.status_code == 404
    assert error_code(off) == "BOLAGET_DISABLED"

  async def test_refuses_a_malformed_as_of(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get(REGISTER, params={"as_of": "2026-13-45"})).status_code == 400

  @pytest.mark.needs_stub("api.corporate.register_state.replay_share_register, api.corporate.view.share_register_view")
  async def test_answers_the_register_the_history_and_the_roles_never_a_full_personnummer(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    loaded = answers(monkeypatch, share_register, "load_share_register_data", register_data())
    answers(monkeypatch, corporate, "load_roles", ROLES_VIEW)
    answers(monkeypatch, people, "load_register_parties", {})
    res = await client.get(REGISTER, params={"as_of": "2026-10-29"})
    assert res.status_code == 200
    data = res.json()["data"]
    (holder,) = data["register"]["holders"]
    expected = {"party_id": ANNA, "name": "Anna Ek", "identity": "XXXXXXXX-1234", "shares": 100, "capital_pct": 100}
    assert {key: holder[key] for key in expected} == expected
    assert "Bildande" in data["events"][0]["text"]
    assert loaded == [("2026-10-29",)]
    assert not re.search(r'"(19|20)\d{6}-?\d{4}"', res.text)

  @pytest.mark.parametrize("role", ["member", "admin"])
  async def test_sends_a_persons_address_e_mail_and_birth_date_to_an_owner_or_admin_only(
    self, role: str, client: httpx.AsyncClient, session: AsyncSession, user: User, views: None, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await make_company(session, user, role=role)
    address = {"line1": "Storgatan 1", "line2": None, "postal_code": "111 22", "city": "Stockholm", "country": "SE"}
    anna = {**ANNA_ROW, "birth_date": "1980-01-01", "address": address, "email": "anna@example.se"}
    answers(monkeypatch, share_register, "load_share_register_data", {"parties": {}})
    answers(monkeypatch, corporate, "load_roles", ROLES_VIEW)
    answers(monkeypatch, people, "load_register_parties", {ANNA: anna})
    data = (await client.get(REGISTER)).json()["data"]
    if role == "member":
      assert data["can_print_full_identity"] is False
      assert data["people"] == [{**anna, "address": None, "email": None, "birth_date": None}]
    else:
      assert data["can_print_full_identity"] is True
      assert data["people"] == [anna]


class TestShareRegisterEvents:
  TRANSFER = {"kind": "overlatelse", "event_date": "2026-10-01", "from_party_id": ANNA, "to_name": "Bo", "share_count": 10, "transfer_reason": "gava"}

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", EVENTS, json={"kind": "anteckning", "event_date": "2026-10-01", "note": "x"})).status_code == 401

  async def test_refuses_an_unknown_kind_or_field(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    registered = answers(monkeypatch, share_register, "register_share_event")
    assert await status(client, "POST", EVENTS, {"kind": "gift", "event_date": "2026-10-01"}) == 400
    assert await status(client, "POST", EVENTS, {"kind": "anteckning", "event_date": "2026-10-01", "personnummer": "198001011234"}) == 400
    assert registered == []

  async def test_previews_with_dry_run_and_enters_the_event_otherwise(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    entered = done({"share_register_event_id": "e2", "event_number": 2, "kind": "overlatelse"}, created=True)
    registered = answers(monkeypatch, share_register, "register_share_event", preview({"kind": "overlatelse"}), entered)
    res = await client.post(EVENTS, params={"dry_run": "true"}, json=self.TRANSFER)
    assert res.status_code == 200
    assert res.json()["data"] == {"kind": "overlatelse"}
    assert registered[0][1] == {"dry_run": True}

    res = await client.post(EVENTS, json=self.TRANSFER)
    assert res.status_code == 201
    assert res.json()["data"]["event_number"] == 2
    assert registered[1] == ({**self.TRANSFER, "created_via": "app"}, {"dry_run": False})

  async def test_answers_a_register_refusal_with_its_code(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, share_register, "register_share_event", refused("SHARE_REGISTER_NOT_HELD", "aktierna 1-10 ägs inte av överlåtaren."))
    res = await client.post(EVENTS, json={**self.TRANSFER, "transfer_reason": "kop"})
    assert res.status_code == 409
    assert error_code(res) == "SHARE_REGISTER_NOT_HELD"


class TestPeople:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "PATCH", PERSON, json={"city": "Lund"})).status_code == 401

  async def test_refuses_an_unknown_field(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert await status(client, "PATCH", PERSON, {"ssn": "1"}) == 400

  async def test_answers_404_for_a_party_outside_the_company(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, people, "save_person_private", refused("BOLAGET_PARTY_NOT_FOUND"))
    assert await status(client, "PATCH", PERSON, {"city": "Lund"}) == 404

  async def test_saves_and_answers_only_the_masked_personnummer(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    saved = answers(monkeypatch, people, "save_person_private", done({"party_id": ANNA, "personnummer_masked": "XXXXXXXX-1234"}))
    renamed = answers(monkeypatch, people, "rename_register_party")
    res = await client.patch(PERSON, json={"personnummer": "19800101-1234", "city": "Lund"})
    assert res.status_code == 200
    assert res.json()["data"] == {"party_id": ANNA, "personnummer_masked": "XXXXXXXX-1234"}
    assert saved == [(company, ANNA, {"personnummer": "19800101-1234", "city": "Lund"})]
    # No name was sent: the party is not touched.
    assert renamed == []

  async def test_checks_the_name_saves_the_particulars_then_writes_the_name(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    order: list[tuple[Any, ...]] = []

    async def rename(_ctx: Any, *args: Any, dry_run: bool = False) -> Any:
      order.append(("rename", *args, dry_run))
      return done({"party_id": ANNA, "name": "Ek Holding AB", "org_number": "5560000001", "changed": True})

    async def save(_session: Any, *args: Any) -> Any:
      order.append(("save", *args))
      return done({"party_id": ANNA, "personnummer_masked": None})

    monkeypatch.setattr(people, "rename_register_party", rename)
    monkeypatch.setattr(people, "save_person_private", save)
    name = {"name": "Ek Holding AB", "org_number": "556000-0001"}
    assert await status(client, "PATCH", PERSON, {**name, "city": "Lund"}) == 200
    assert order == [("rename", ANNA, name, True), ("save", company, ANNA, {"city": "Lund"}), ("rename", ANNA, name, False)]

  async def test_saves_nothing_when_the_name_is_refused_and_says_why(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, people, "rename_register_party", refused("BOLAGET_PARTY_INVALID", "Organisationsnumret är inte giltigt."))
    saved = answers(monkeypatch, people, "save_person_private")
    res = await client.patch(PERSON, json={"org_number": "1234", "city": "Lund"})
    assert res.status_code == 400
    assert error_code(res) == "BOLAGET_PARTY_INVALID"
    assert res.json()["error"]["message"] == "Organisationsnumret är inte giltigt."
    assert saved == []

  async def test_leaves_the_name_alone_when_the_particulars_are_refused(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    renamed = answers(monkeypatch, people, "rename_register_party", done({"party_id": ANNA, "name": "Anna Berg", "changed": True}))
    answers(monkeypatch, people, "save_person_private", refused("BOLAGET_PERSONNUMMER_INVALID"))
    assert await status(client, "PATCH", PERSON, {"name": "Anna Berg", "personnummer": "123"}) == 400
    # Checked, never written.
    assert [call[-1] for call in renamed] == [{"dry_run": True}]

  async def test_refuses_an_empty_name_before_anything_is_read(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    renamed = answers(monkeypatch, people, "rename_register_party")
    assert await status(client, "PATCH", PERSON, {"name": "  "}) == 400
    assert renamed == []

  async def test_clears_the_email_only_for_an_empty_string_and_trims_an_address(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    saved = answers(monkeypatch, people, "save_person_private", done({"party_id": ANNA, "personnummer_masked": None}))
    res = await client.patch(PERSON, json={"email": "  "})
    assert (res.status_code, saved) == (400, [])
    assert res.json()["errors"] == [{"field": "email", "message": "Invalid email address", "code": "invalid_format"}]
    for sent in ("", " a@b.se "):
      assert await status(client, "PATCH", PERSON, {"email": sent}) == 200
    assert [call[2] for call in saved] == [{"email": ""}, {"email": "a@b.se"}]


class TestSetup:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    completed = answers(monkeypatch, share_register, "complete_share_register_setup")
    assert (await anonymous(app, "POST", SETUP, json={})).status_code == 401
    assert completed == []

  async def test_answers_404_outside_the_rollout_and_refuses_an_unknown_field(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    completed = answers(monkeypatch, share_register, "complete_share_register_setup")
    assert await status(client, "POST", SETUP, {"setup_completed_at": "2020-01-01"}) == 400
    outside_the_rollout(monkeypatch)
    assert await status(client, "POST", SETUP, {}) == 404
    assert completed == []

  async def test_previews_with_dry_run_and_completes_the_setup_otherwise(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    held = {"total_shares": 100, "holders": 1, "last_event_number": 1, "warnings": []}
    completed = answers(
      monkeypatch, share_register, "complete_share_register_setup", preview(held), done({"setup_completed_at": "2026-10-29T09:00:00Z", "completed_now": True})
    )
    res = await client.post(SETUP, params={"dry_run": "true"}, json={})
    assert res.status_code == 200
    assert res.json()["data"] == held
    assert completed[0][-1] == {"dry_run": True}

    res = await client.post(SETUP, json={"expected_last_event_number": 1})
    assert res.status_code == 200
    assert res.json()["data"]["setup_completed_at"] == "2026-10-29T09:00:00Z"
    assert completed[1] == ({"expected_last_event_number": 1}, {"dry_run": False})

  async def test_answers_an_empty_register_and_a_register_that_has_moved_on_with_their_codes(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    stale = refused("SHARE_REGISTER_STALE", details={"last_event_number": 2})
    answers(monkeypatch, share_register, "complete_share_register_setup", refused("SHARE_REGISTER_EMPTY"), stale)
    empty = await client.post(SETUP, json={})
    assert empty.status_code == 409
    assert error_code(empty) == "SHARE_REGISTER_EMPTY"
    assert await status(client, "POST", SETUP, {"expected_last_event_number": 1}) == 409


class TestRoles:
  BO = {"name": "Bo", "role": "vd", "valid_from": "2026-01-01"}

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", "/bolaget/roles", json=self.BO)).status_code == 401

  async def test_refuses_a_verklig_huvudman_recorded_by_an_assessment_and_a_bad_date(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert await status(client, "POST", "/bolaget/roles", {**self.BO, "role": "verklig_huvudman"}) == 400
    assert await status(client, "POST", "/bolaget/roles", {**self.BO, "valid_from": "igår"}) == 400

  async def test_adds_the_role(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    added = answers(monkeypatch, roles, "add_company_role", done({"company_role_id": "r1", "party_id": "p1"}, created=True))
    assert await status(client, "POST", "/bolaget/roles", self.BO) == 201
    given = added[0][0]
    assert (given["party"]["name"], given["role"], given["source"]) == ("Bo", "vd", "person")


class TestBeneficialOwners:
  URL = "/bolaget/beneficial-owners/assessments"
  VALID = {
    "assessed_on": "2026-10-29",
    "conclusion": "owners_identified",
    "owners": [{"party_id": ANNA}],
    "family_aggregation_checked": True,
    "control_agreements": False,
  }

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", self.URL, json=self.VALID)).status_code == 401

  async def test_refuses_a_missing_family_question(self, client: httpx.AsyncClient, company: UUID) -> None:
    body = {key: value for key, value in self.VALID.items() if key != "family_aggregation_checked"}
    assert await status(client, "POST", self.URL, body) == 400

  async def test_records_the_assessment(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = done({"beneficial_owner_assessment_id": "a1", "changed": True, "deadline_source_key": "bolaget:verklig-huvudman:a1"}, created=True)
    answers(monkeypatch, beneficial_owners, "confirm_beneficial_owners", recorded)
    res = await client.post(self.URL, json=self.VALID)
    assert res.status_code == 201
    assert res.json()["data"]["deadline_source_key"] == "bolaget:verklig-huvudman:a1"


class TestExports:
  async def test_refuses_an_unknown_format(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get("/bolaget/aktiebok/export", params={"format": "xls"})).status_code == 400

  @pytest.mark.needs_stub("api.corporate.register_state.replay_share_register, api.corporate.pdf_data.build_aktiebok_pdf_data")
  @pytest.mark.parametrize(("role", "identity"), [("member", "XXXXXXXX-1234"), ("owner", "19800101-1234")])
  async def test_answers_the_csv_with_the_full_personnummer_only_for_an_owner_or_admin(
    self, role: str, identity: str, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await make_company(session, user, role=role)
    answers(monkeypatch, share_register, "load_share_register_data", register_data())
    answers(monkeypatch, corporate, "load_roles", ROLES_VIEW)
    read = answers(monkeypatch, people, "load_full_identity", {ANNA: "19800101-1234"})
    res = await client.get("/bolaget/aktiebok/export", params={"format": "csv", "view": "holders"})
    assert res.status_code == 200
    assert "text/csv" in res.headers["content-type"]
    assert f"Anna Ek;{identity};100" in res.text
    assert bool(read) == (role == "owner")

  async def test_answers_404_for_a_holder_the_register_does_not_name(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, share_register, "load_share_register_data", {"as_of": "2026-10-29", "parties": {}})
    answers(monkeypatch, people, "load_full_identity", {})
    monkeypatch.setattr(register_endpoints.pdf_data, "build_holder_extract_data", lambda *_args, **_kwargs: None)
    assert (await client.get("/bolaget/holders/nobody/extract")).status_code == 404


async def test_the_registers_open_without_the_whole_rollout(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  """The registers' scope, which the TS route tests mocked away."""
  outside_the_rollout(monkeypatch)
  monkeypatch.setattr(settings, "BOLAGET_REGISTERS_COMPANY_IDS", "*")
  assert await status(client, "POST", "/bolaget/roles", {}) == 400
  assert await status(client, "GET", "/bolaget/capital") == 404
