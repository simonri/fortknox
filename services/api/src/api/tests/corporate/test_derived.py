"""Port of src/lib/bolaget/__tests__/derived.test.ts (17): what is derived from the aktiebok and the registry snapshot.

The pdf data (8) and csv (1) cases wait for their libraries (corporate.api.02 and corporate.api.04). The two proposals run on the
summaries the TS cases replay to (register_state is corporate.api.04's), and system_deadlines' own rules are here too."""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.common.switches.bolaget_switch import bolaget_rollout, is_bolaget_enabled
from api.corporate import csv_export, pdf_data, register_state, repository
from api.corporate.beneficial_owners import propose_beneficial_owners
from api.corporate.errors import bolaget_failure
from api.corporate.people import PartyRefError
from api.corporate.register_state import ShareRegisterError
from api.corporate.share_capital_reconciliation import reconcile_with_settings
from api.corporate.system_deadlines import SystemDeadlineDraft, initial_deadline_status, write_system_deadline
from api.corporate.tic_seed import lists_representatives, role_from_position, roles_from_tic_snapshot, signatory_rules_from_tic_snapshot
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

CLASS_A: dict[str, Any] = {
  "id": "class-a",
  "code": "A",
  "name": "Stamaktier",
  "votes_per_share": 1,
  "forbehall_samtycke": False,
  "forbehall_forkop": True,
  "forbehall_hembud": False,
  "forbehall_omvandling": False,
  "forbehall_inlosen": False,
  "forbehall_text": "Förköpsförbehåll enligt § 9",
  "bolagsordning_reference": "§ 9",
}
_NONE = (
  "share_class_id",
  "to_share_class_id",
  "from_party_id",
  "to_party_id",
  "range_start",
  "range_end",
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
)


def ev(id_: str, number: int, kind: str, on: str, **fields: Any) -> dict[str, Any]:
  row = {"id": id_, "event_number": number, "kind": kind, "event_date": on, "created_at": "2026-02-01T10:00:00Z"}
  return {**dict.fromkeys(_NONE), **row, **fields}


def shares(start: int, end: int, **fields: Any) -> dict[str, Any]:
  return {"share_class_id": "class-a", "range_start": start, "range_end": end, **fields}


def party(party_id: str, name: str, kind: str = "person", **fields: Any) -> dict[str, Any]:
  empty = dict.fromkeys(("org_number", "personnummer_masked", "foreign_id_masked", "birth_date", "address", "email"))
  return {**empty, "party_id": party_id, "name": name, "kind": kind, **fields}


STREET = {"line1": "Storgatan 1", "line2": None, "postal_code": "111 22", "city": "Stockholm", "country": "SE"}
PARTIES: dict[str, Any] = {
  "anna": party("anna", "Anna Ek", personnummer_masked="XXXXXXXX-1234", address=STREET),
  "bo": party("bo", "Bo Holding AB", "company", org_number="5560000001"),
  "cia": party("cia", "Cia Ek"),
}
EVENTS = [
  ev("e1", 1, "bildande", "2020-01-10", **shares(1, 500, to_party_id="anna", price_total=25000)),
  ev("e2", 2, "bildande", "2020-01-10", **shares(501, 750, to_party_id="bo")),
  ev("e3", 3, "bildande", "2020-01-10", **shares(751, 1000, to_party_id="cia")),
  ev("e4", 4, "aktiebrev", "2020-02-01", range_start=1, range_end=500, aktiebrev_number="1", aktiebrev_action="issued"),
  ev("e5", 5, "overlatelse", "2021-01-01", **shares(991, 1000, from_party_id="cia", to_party_id="anna", transfer_reason="gava")),
  ev("e6", 6, "rattelse", "2021-02-01", corrects_event_id="e5", note="Fel datum"),
]


def register_data(as_of: str = "2026-10-29") -> dict[str, Any]:
  replay = register_state.replay_share_register(EVENTS, as_of)
  return {
    "as_of": as_of,
    "is_avstamningsbolag": False,
    "setup_completed_at": None,
    "classes": [CLASS_A],
    "events": EVENTS,
    "replay": replay,
    "summary": register_state.summarize_holdings(replay["ranges"], [CLASS_A]),
    "parties": PARTIES,
    "reconciliation": reconcile_with_settings(replay["total_shares"], aktiekapital=25000, antal_aktier=1000),
    "note_problems": replay["note_problems"],
  }


def role(id_: str, party_id: str, kind: str, label: str) -> dict[str, Any]:
  row = {"valid_from": "2020-01-10", "valid_to": None, "source": "registry_tic", "decision_id": None, "registered_at": None, "details": {}}
  return {"id": id_, "party_id": party_id, "role": kind, **row, "created_at": "", "party": PARTIES[party_id], "label_sv": label, "active": True}


ROLES: dict[str, Any] = {
  "as_of": "2026-10-29",
  "signatory_rule": "Firman tecknas av styrelsen",
  "roles": [role("r1", "anna", "styrelseordforande", "Styrelseordförande"), role("r2", "cia", "styrelsesuppleant", "Styrelsesuppleant")],
  "signatory_rules": [],
  "board": [],
  "ceo": None,
}
T_AB: pdf_data.PdfCompany = {"name": "T AB", "org_number": None}


class TestTicSeed:
  @pytest.mark.parametrize(
    ("position_type", "description", "expected"),
    [
      ("ceo", "Verkställande direktör", "vd"),
      (None, "Vice verkställande direktör", "vice_vd"),
      ("boardMember", "Styrelseledamot", "styrelseledamot"),
      (None, "Styrelseordförande", "styrelseordforande"),
      (None, "Styrelsesuppleant", "styrelsesuppleant"),
      (None, "Huvudansvarig revisor", "huvudansvarig_revisor"),
      (None, "Revisorssuppleant", "revisorssuppleant"),
      (None, "Revisor", "revisor"),
      (None, "Extern firmatecknare", "sarskild_firmatecknare"),
      (None, "Lekmannarevisor", None),
      ("unknownThing", None, None),
    ],
  )
  def test_maps_registry_positions_to_roles_the_specific_before_the_general(
    self, position_type: str | None, description: str | None, expected: str | None
  ) -> None:
    assert role_from_position(position_type, description) == expected

  def test_reads_representatives_defensively_one_row_per_person_and_role(self) -> None:
    anna = {"name": "Anna Ek", "positionType": "ceo", "positionDescription": "Verkställande direktör", "positionStart": "2020-01-10T00:00:00"}
    auditor = {"name": "Revisionsbyrån AB", "positionDescription": "Revisor", "positionStart": None}
    unnamed = {"name": None, "positionDescription": "Styrelseledamot"}
    roles = roles_from_tic_snapshot({"representatives": [anna, anna, auditor, unnamed, "garbage"]})
    vd = {"name": "Anna Ek", "kind": "person", "role": "vd", "valid_from": "2020-01-10", "valid_to": None, "position": "Verkställande direktör"}
    revisor = {"name": "Revisionsbyrån AB", "kind": "company", "role": "revisor", "valid_from": None, "valid_to": None, "position": "Revisor"}
    assert roles == [vd, revisor]
    assert roles_from_tic_snapshot(None) == roles_from_tic_snapshot({"representatives": "x"}) == []

  def test_takes_only_a_list_with_someone_on_it_as_an_answer_about_the_board(self) -> None:
    assert lists_representatives({"representatives": [{"name": "Anna Ek"}]})
    # A role a company holds comes without a person's name: still an answer.
    assert lists_representatives({"representatives": [{"name": None, "positionDescription": "Revisor"}]})
    empty: list[Any] = [None, "x", {}, {"representatives": []}, {"representatives": "x"}]
    for snapshot in [*empty, {"representatives": [], "incompleteSections": ["representatives"]}]:
      assert not lists_representatives(snapshot)

  def test_splits_run_on_firmateckning_clauses_and_drops_the_list_markers(self) -> None:
    run_on = {"description": "> Firman tecknas av styrelsen > Firman tecknas av två ledamöter i förening"}
    rules = signatory_rules_from_tic_snapshot({"signatory": [run_on, {"description": "Firman tecknas av styrelsen"}, {}]})
    assert rules == ["Firman tecknas av styrelsen", "Firman tecknas av två ledamöter i förening"]


def summary(**votes: int) -> dict[str, Any]:
  """What the TS cases replay to: one share, one vote."""
  total = sum(votes.values())
  holders = [{"party_id": key, "votes": n, "votes_pct": n * 100 / total, "capital_pct": n * 100 / total} for key, n in votes.items()]
  return {"total_shares": total, "total_votes": total, "holders": holders}


class TestProposeBeneficialOwners:
  def test_proposes_persons_with_more_than_25_percent_of_the_votes_and_lists_companies_for_investigation(self) -> None:
    p = propose_beneficial_owners(summary(anna=500, bo=250, cia=250), PARTIES, "2026-10-29")
    assert [(o["name"], o["votes_pct"]) for o in p["owners"]] == [("Anna Ek", 50)]
    assert p["owners"][0]["extent"] == "50 % av rösterna och 50 % av kapitalet genom eget ägande."
    # Exactly 25 % is not more than 25 %.
    assert (p["indirect"], p["conclusion"]) == ([], "owners_identified")

  def test_concludes_no_beneficial_owner_when_nobody_holds_more_than_a_quarter(self) -> None:
    p = propose_beneficial_owners(summary(bo=75, anna=25), PARTIES, "2026-01-01")
    assert (p["owners"], [o["name"] for o in p["indirect"]], p["conclusion"]) == ([], ["Bo Holding AB"], "no_beneficial_owner")


@pytest.mark.needs_stub("api.corporate.pdf_data.build_aktiebok_pdf_data")
class TestPdfData:
  def test_prints_shares_in_numerical_order_with_identity_address_aktiebrev_and_the_8_45_flag(self) -> None:
    company: pdf_data.PdfCompany = {"name": "Testbolaget AB", "org_number": "5561234567"}
    data = pdf_data.build_aktiebok_pdf_data(register_data(), ROLES, company, generated_at="2026-10-29")
    assert data["total_shares"] == 1000
    assert [(r["range_start"], r["range_end"], r["holder_name"], r["aktiebrev"], r["board_flag"]) for r in data["rows"]] == [
      (1, 500, "Anna Ek", "Nr 1 (2020-02-01)", True),
      (501, 750, "Bo Holding AB", None, False),
      (751, 1000, "Cia Ek", None, True),
    ]
    assert (data["rows"][0]["identity"], data["rows"][0]["address"]) == ("XXXXXXXX-1234", "Storgatan 1, 111 22 Stockholm")
    assert data["rows"][1]["identity"] == "556000-0001"
    assert data["classes"][0]["forbehall"] == ["Förköpsförbehåll (4 kap. 18 § ABL)"]
    assert data["officer_holdings"] == [
      {"name": "Anna Ek", "roles": "Styrelseordförande", "shares": 500},
      {"name": "Cia Ek", "roles": "Styrelsesuppleant", "shares": 250},
    ]
    history = {h["event_number"]: h for h in data["history"]}
    assert history[5]["voided"] is True
    assert history[6]["text"] == "Rättelse av anteckning nr 5. Fel datum"
    assert data["full_identity"] is False

  def test_prints_the_full_personnummer_when_given(self) -> None:
    full = {"anna": "19800101-1234"}
    data = pdf_data.build_aktiebok_pdf_data(register_data(), ROLES, T_AB, generated_at="2026-10-29", full_personnummer=full)
    assert (data["rows"][0]["identity"], data["full_identity"]) == ("19800101-1234", True)

  def test_describes_a_transfer_with_its_reason_and_price(self) -> None:
    moved = shares(1, 10, from_party_id="anna", to_party_id="cia", transfer_reason="kop", price_total=1500)
    described = pdf_data.describe_event(ev("t", 9, "overlatelse", "2022-01-01", **moved), PARTIES, [CLASS_A], {})
    # The space in the amount is what Intl's sv-SE grouping prints (a no-break space).
    assert described.replace("\u00a0", " ") == "Överlåtelse (köp): aktie 1-10 (10 st, serie A) från Anna Ek till Cia Ek, 1 500,00 kr"

  def test_builds_a_holder_extract_with_only_the_entries_that_name_them(self) -> None:
    extract = pdf_data.build_holder_extract_data(register_data(), "bo", T_AB, generated_at="2026-10-29")
    assert (extract["shares"], extract["capital_pct"]) == (250, 25)
    assert [(r["range_start"], r["range_end"]) for r in extract["rows"]] == [(501, 750)]
    assert [h["event_number"] for h in extract["history"]] == [2]
    assert pdf_data.build_holder_extract_data(register_data(), "nobody", T_AB, generated_at="x") is None

  def test_builds_an_aktiebrev_for_one_holder_with_the_board_as_signers(self) -> None:
    data = register_data()
    on_issue = register_state.replay_share_register(EVENTS, "2020-02-01")
    brev = pdf_data.build_aktiebrev_data(EVENTS[3], data, on_issue, ROLES, {"name": "T AB", "org_number": "5561234567"})
    assert (brev["number"], brev["issued_on"], brev["count"], brev["class_code"]) == ("1", "2020-02-01", 500, "A")
    assert brev["holder"]["name"] == "Anna Ek"
    assert brev["forbehall"] == ["Förköpsförbehåll (4 kap. 18 § ABL)"]
    assert brev["signers"] == [{"name": "Anna Ek", "role": "Styrelseordförande"}]
    assert pdf_data.build_aktiebrev_data(EVENTS[0], data, data["replay"], ROLES, T_AB) is None
    # ABL 6:2 p. 1: the certificate states the bolagskategori.
    assert brev["company_category"] == "Privat aktiebolag"

  def test_reads_the_bolagskategori_from_the_name(self) -> None:
    for name in ("T AB", "Republik Media AB"):
      assert pdf_data.company_category(name) == "Privat aktiebolag"
    for name in ("Stora Bolaget AB (publ)", "Stora Publikt Aktiebolag"):
      assert pdf_data.company_category(name) == "Publikt aktiebolag"

  def test_describes_a_holding_carried_over_from_an_earlier_register(self) -> None:
    opening = shares(1, 500, to_party_id="anna", note="Tidigare aktiebok i pärm hos styrelsen")
    described = pdf_data.describe_event(ev("o", 1, "ingaende", "2026-01-01", **opening), PARTIES, [CLASS_A], {})
    assert described == (
      "Ingående innehav: aktie 1-500 (500 st, serie A) hos Anna Ek, överfört från bolagets tidigare aktiebok. " + "Tidigare aktiebok i pärm hos styrelsen"
    )

  def test_states_the_day_of_the_event_in_an_entry_that_carries_the_day_it_was_made(self) -> None:
    gift = shares(1, 10, occurred_on="2026-10-01", from_party_id="anna", to_party_id="cia", transfer_reason="gava")
    described = pdf_data.describe_event(ev("t2", 10, "overlatelse", "2026-11-22", **gift), PARTIES, [CLASS_A], {})
    assert described == "Överlåtelse (gåva): aktie 1-10 (10 st, serie A) från Anna Ek till Cia Ek. Händelsens dag 2026-10-01"
    # A free-text note says it too.
    note = ev("n", 11, "anteckning", "2026-11-22", occurred_on="2026-10-01", note="Hembud avslutat.")
    assert pdf_data.describe_event(note, PARTIES, [CLASS_A], {}) == "Anteckning: Hembud avslutat. Händelsens dag 2026-10-01"
    note = ev("n2", 12, "anteckning", "2026-11-22", note="Hembud avslutat.")
    assert pdf_data.describe_event(note, PARTIES, [CLASS_A], {}) == "Anteckning: Hembud avslutat."


@pytest.mark.needs_stub("api.corporate.pdf_data.build_aktiebok_pdf_data")
def test_csv_writes_semicolon_rows_with_a_bom_in_three_views() -> None:
  data = pdf_data.build_aktiebok_pdf_data(register_data(), ROLES, T_AB, generated_at="2026-10-29")
  rows = csv_export.aktiebok_csv(data, "shares")
  assert rows.startswith("\ufeffAktienummer från;")
  assert "1;500;500;A;Anna Ek;XXXXXXXX-1234;Storgatan 1, 111 22 Stockholm;Nr 1 (2020-02-01);;Ja" in rows
  assert "Anna Ek;XXXXXXXX-1234;500;500;50;50;Ja" in csv_export.aktiebok_csv(data, "holders")
  assert csv_export.aktiebok_csv(data, "history").split("\r\n")[0] == "\ufeffNr;Datum;Införd;Typ;Anteckning;Rättad"


def test_reconcile_with_settings_compares_the_register_with_antal_aktier() -> None:
  match = reconcile_with_settings(1000, aktiekapital=25000, antal_aktier=1000)
  assert match == {"status": "match", "register_shares": 1000, "settings_shares": 1000, "aktiekapital": 25000, "kvotvarde": 25}
  assert reconcile_with_settings(900, aktiekapital=25000, antal_aktier=1000)["status"] == "mismatch"
  assert reconcile_with_settings(900, aktiekapital=None, antal_aktier=None)["status"] == "settings_empty"
  assert reconcile_with_settings(0, aktiekapital=25000, antal_aktier=1000)["status"] == "register_empty"
  assert reconcile_with_settings(0, aktiekapital=None, antal_aktier=None)["status"] == "both_empty"


def test_bolaget_switch_opens_for_listed_ids_or_everyone_nobody_when_unset() -> None:
  listed = {"BOLAGET_COMPANY_IDS": "x, abc ,abc"}
  assert bolaget_rollout({}) == []
  assert not is_bolaget_enabled("abc", {})
  assert is_bolaget_enabled("abc", {"BOLAGET_COMPANY_IDS": "*"})
  assert is_bolaget_enabled("ABC", listed)
  assert bolaget_rollout(listed) == ["x", "abc"]
  assert not is_bolaget_enabled(None, {"BOLAGET_COMPANY_IDS": "*"})


class TestBolagetFailure:
  """errors.ts has no TS test of its own."""

  def test_keeps_the_codes_and_sentences_of_the_registers(self) -> None:
    held = bolaget_failure(ShareRegisterError("SHARE_REGISTER_NOT_HELD", "Aktie 1-10 ägs inte av Anna.", 4))
    assert (held.code, held.message_sv, held.details) == ("SHARE_REGISTER_NOT_HELD", "Aktie 1-10 ägs inte av Anna.", {"event_number": 4})
    assert bolaget_failure(ShareRegisterError("SHARE_REGISTER_NOT_HELD", "x")).details is None
    assert bolaget_failure(PartyRefError("BOLAGET_PARTY_INVALID", "Ange namn.")).message_sv == "Ange namn."

  def test_reads_a_database_code_and_hands_on_what_it_does_not_know(self) -> None:
    assert bolaget_failure(RuntimeError("SHARE_REGISTER_STALE: read it again")).code == "SHARE_REGISTER_STALE"
    unknown = RuntimeError("boom")
    assert (bolaget_failure(unknown).code, bolaget_failure(unknown).error) == ("UNKNOWN_ERROR", unknown)


class TestSystemDeadlines:
  """system-deadlines.ts has no TS test of its own."""

  def test_needs_action_within_two_weeks(self) -> None:
    days = ("2026-06-16", "2026-06-15", "2026-06-01", "2026-05-31")
    assert [initial_deadline_status(day, "2026-06-01") for day in days] == ["upcoming", "action_needed", "action_needed", "overdue"]

  @pytest.mark.asyncio
  async def test_moves_with_its_draft_until_a_person_has_answered_it(self, session: AsyncSession, company: UUID) -> None:
    async def write(due_on: str, title: str = "Anmäl") -> dict[str, Any]:
      row = await repository.deadline_by_source_key(session, company, "bolaget:x")
      draft = SystemDeadlineDraft(source_key="bolaget:x", title=title, due_on=due_on, notes="n", priority="critical")
      await write_system_deadline(session, company, draft, row, "2026-06-01")
      written = await repository.deadline_by_source_key(session, company, "bolaget:x")
      assert written is not None
      return written

    first = await write("2026-08-01")
    assert (first["due_date"], first["status"]) == ("2026-08-01", "upcoming")
    moved = await write("2026-06-10", "Anmäl nu")
    assert (moved["id"], moved["due_date"], moved["title"], moved["status"]) == (first["id"], "2026-06-10", "Anmäl nu", "action_needed")
    # A person is working on it: the date moves, the status stays.
    await session.execute(text("UPDATE deadlines SET status = 'in_progress' WHERE company_id = :c"), {"c": company})
    assert (await write("2026-05-01"))["status"] == "in_progress"
    await session.execute(text("UPDATE deadlines SET dismissed_at = now() WHERE company_id = :c"), {"c": company})
    assert (await write("2026-09-01"))["due_date"] == "2026-05-01"
    row = (await session.execute(text("SELECT due_date, source, user_id FROM deadlines WHERE company_id = :c"), {"c": company})).one()
    assert (row.due_date, row.source, row.user_id) == (date(2026, 5, 1), "system", None)
