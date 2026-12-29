"""Signing the minutes (corporate.api.03 part 1): the PDF with the aktiebok behind it, by hand, with BankID, and a meeting that follows its
signing request. src/lib/bolaget/meetings/signing.ts and signing-sync.ts have no test of their own in Accounted. The meeting view, the
aktiebok's PDF, the roles service and api.signing's requests (later chunks) are answered here."""

import io
from typing import Any

import pypdfium2
import pytest
import pytest_asyncio
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.common.pdf.render import html_to_pdf
from api.corporate import pdf, pdf_data, people
from api.corporate import roles as company_roles
from api.corporate.meetings import view
from api.corporate.meetings.signing import render_meeting_pdf, request_meeting_signatures, sign_meeting_manually
from api.corporate.meetings.signing_sync import sync_meeting_signing
from api.signing import requests
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.corporate.conftest import done, refused
from api.tests.corporate.meetings_world import TODAY, MeetingWorld, meeting_world
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BY_HAND = {"signedOn": "2027-02-25", "signatureNames": " Anna Ek ", "file": None}


class Signing(MeetingWorld):
  """What the faked services were asked, and what they answer."""

  added: OperationOutcome
  created: OperationOutcome | None
  asked_requests: list[Any]
  full: list[Any]


@pytest_asyncio.fixture
async def world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Signing:
  world = await meeting_world(session, monkeypatch)
  world.__class__ = Signing
  assert isinstance(world, Signing)
  world.added, world.created, world.asked_requests, world.full = done({"company_role_id": "r9"}, created=True), None, [], []

  async def end_company_role(*_args: Any, **_kwargs: Any) -> OperationOutcome:
    return done({"company_role_id": "r1"})

  async def add_company_role(*_args: Any, **_kwargs: Any) -> OperationOutcome:
    return world.added

  async def build_meeting_view(_ctx: Any, record: Any) -> Any:
    signers = [{"party_id": world.anna, "name": "Anna Ek", "role_label": "Ordförande"}, {"party_id": world.bo, "name": "Bo Ek", "role_label": "Justerare"}]
    empty: dict[str, Any] = {"chair": None, "secretary": None, "adjusters": [], "voting_list": None, "present": None, "decisions": []}
    return {**record, **empty, "title": "Årsstämma 2027-02-20", "signers": signers if record["place"] != "utan undertecknare" else []}

  async def render_aktiebok_pdf(_data: Any) -> bytes:
    return html_to_pdf("<title>Aktiebok</title><p>Aktieboken</p>")

  async def load_full_personnummer(_session: Any, _company_id: Any, party_ids: Any) -> dict[str, str]:
    return dict.fromkeys(party_ids, "19800101-1234")

  async def load_register_parties(*_args: Any) -> Any:
    return world.register()["parties"]

  async def signing_start_refusal(*_args: Any, **_kwargs: Any) -> None:
    return None

  async def create_signing_request(_ctx: Any, input_: Any) -> OperationOutcome:
    world.asked_requests.append(input_)
    return world.created or done({"signing_request_id": await world.signing_request()}, created=True)

  monkeypatch.setattr(company_roles, "end_company_role", end_company_role)
  monkeypatch.setattr(company_roles, "add_company_role", add_company_role)
  monkeypatch.setattr(view, "build_meeting_view", build_meeting_view)
  monkeypatch.setattr(pdf_data, "build_aktiebok_pdf_data", lambda *_args, full_personnummer, **_kwargs: world.full.append(full_personnummer))
  monkeypatch.setattr(pdf, "render_aktiebok_pdf", render_aktiebok_pdf)
  monkeypatch.setattr(people, "load_full_personnummer", load_full_personnummer)
  monkeypatch.setattr(people, "load_register_parties", load_register_parties)
  monkeypatch.setattr(requests, "signing_start_refusal", signing_start_refusal)
  monkeypatch.setattr(requests, "create_signing_request", create_signing_request)
  return world


async def _held(world: MeetingWorld, *, election: bool = True, **over: Any) -> str:
  meeting_id = await world.meeting(meeting_date="2027-02-20", **over)
  if election:
    await world.decision(meeting_id, 1, "val_styrelse", {"members": [{"party_id": world.bo, "name": "Bo Ek", "role": "styrelseledamot"}]})
  await world.set(meeting_id, "status = 'held', held_at = '2027-02-20T12:00:00Z'")
  return meeting_id


def _pages(rendered: bytes) -> tuple[str, list[str]]:
  document = pypdfium2.PdfDocument(io.BytesIO(rendered))
  return document.get_metadata_dict()["Title"], [page.get_textpage().get_text_range() for page in document]


class TestThePdf:
  async def test_puts_the_aktiebok_of_the_meeting_day_behind_the_minutes_of_a_stamma(self, world: Signing) -> None:
    meeting = await view.build_meeting_view(world.ctx, await world.record(await _held(world)))
    [company] = await world.rows("SELECT name FROM companies WHERE id = :c")
    title, pages = _pages(await render_meeting_pdf(world.ctx, meeting, full_personnummer=False))
    assert title == f"Årsstämma 2027-02-20 {company.name}"
    assert "Protokoll" in pages[0]
    assert "Aktieboken" in pages[-1]
    assert (world.asked, world.full) == (["2027-02-20"], [None])
    await render_meeting_pdf(world.ctx, meeting, full_personnummer=True)
    assert world.full[-1] == {world.anna: "19800101-1234", world.bo: "19800101-1234"}

  async def test_prints_board_minutes_alone(self, world: Signing) -> None:
    meeting_id = await _held(world, kind="styrelsemote", organ="styrelse", fiscal_period_id=None)
    meeting = await view.build_meeting_view(world.ctx, await world.record(meeting_id))
    title, pages = _pages(await render_meeting_pdf(world.ctx, meeting, full_personnummer=True))
    assert title.startswith("Protokoll nr 1 ")
    assert not any("Aktieboken" in page for page in pages)
    assert world.asked == []


class TestSignedByHand:
  async def test_applies_the_elections_archives_the_scan_and_freezes_the_minutes(self, world: Signing) -> None:
    meeting_id = await _held(world)
    scan = {"name": "Signerat.pdf", "buffer": html_to_pdf("<p>Signerat</p>"), "type": "application/pdf"}
    outcome = await sign_meeting_manually(world.ctx, meeting_id, {**BY_HAND, "file": scan})
    assert outcome.ok
    assert (outcome.data["status"], outcome.data["roles_added"], outcome.data["roles_ended"]) == ("signed", ["r9"], ["r1"])
    record = await world.record(meeting_id)
    assert (record["status"], record["signature_names"], record["signed_document_id"]) == ("signed", "Anna Ek", outcome.data["signed_document_id"])
    # Noon in Stockholm on the day of the signature.
    assert record["signed_at"] is not None
    assert record["signed_at"].startswith("2027-02-25T11:00:00")
    [document] = await world.rows("SELECT id::text, file_name FROM document_attachments WHERE company_id = :c")
    assert tuple(document) == (record["signed_document_id"], "Signerat.pdf")
    assert (await sign_meeting_manually(world.ctx, meeting_id, BY_HAND)).code == "CORPORATE_MEETING_LOCKED"

  async def test_refuses_a_draft_a_day_outside_the_meeting_and_today_and_a_bad_file(self, world: Signing) -> None:
    draft = await world.meeting(meeting_date="2027-02-20")
    assert (await sign_meeting_manually(world.ctx, draft, BY_HAND)).code == "CORPORATE_MEETING_NOT_HELD"
    meeting_id = await _held(world)
    for day in ("2027-02-19", "2027-03-02"):
      assert (await sign_meeting_manually(world.ctx, meeting_id, {**BY_HAND, "signedOn": day})).code == "BOLAGET_DATES_INVALID"
    script = {"name": "x.sh", "buffer": b"x", "type": "text/x-sh"}
    outcome = await sign_meeting_manually(world.ctx, meeting_id, {**BY_HAND, "file": script})
    assert (outcome.code, "Otillåten filtyp" in outcome.details["reason"]) == ("CORPORATE_MEETING_FILE_INVALID", True)
    await world.set(meeting_id, "signing_request_id = CAST(:r AS uuid)", r=await world.signing_request())
    assert (await sign_meeting_manually(world.ctx, meeting_id, BY_HAND)).code == "CORPORATE_MEETING_SIGNING_PENDING"

  async def test_leaves_the_minutes_unsigned_when_a_role_is_refused(self, world: Signing) -> None:
    meeting_id = await _held(world)
    world.added = refused("BOLAGET_PARTY_NOT_FOUND")
    assert (await sign_meeting_manually(world.ctx, meeting_id, {**BY_HAND, "signedOn": TODAY})).code == "BOLAGET_PARTY_NOT_FOUND"
    assert (await world.record(meeting_id))["status"] == "held"
    world.added = refused("COMPANY_ROLE_DUPLICATE")
    outcome = await sign_meeting_manually(world.ctx, meeting_id, {**BY_HAND, "signedOn": TODAY})
    assert (outcome.ok, [w["code"] for w in outcome.warnings]) == (True, ["COMPANY_ROLE_DUPLICATE"])


class TestSentForBankid:
  async def test_archives_the_minutes_masked_and_asks_every_signer(self, world: Signing) -> None:
    meeting_id = await _held(world)
    outcome = await request_meeting_signatures(world.ctx, meeting_id)
    assert outcome.ok
    record = await world.record(meeting_id)
    assert (record["status"], record["signing_request_id"]) == ("held", outcome.data["signing_request_id"])
    [asked] = world.asked_requests
    assert (asked["document_id"], asked["title"], asked["send_email"]) == (record["minutes_document_id"], "Årsstämma 2027-02-20, 2027-02-20", True)
    assert [(s["name"], s["email"], s["role_label"]) for s in asked["signers"]] == [
      ("Anna Ek", "anna@example.com", "Ordförande"),
      ("Bo Ek", None, "Justerare"),
    ]
    assert world.full == [None]
    [archived] = await world.rows("SELECT file_name, upload_source FROM document_attachments WHERE id = CAST(:d AS uuid)", d=record["minutes_document_id"])
    assert tuple(archived) == ("Protokoll_arsstamma_2027-02-20.pdf", "system")
    assert (await request_meeting_signatures(world.ctx, meeting_id)).code == "CORPORATE_MEETING_SIGNING_PENDING"

  async def test_refuses_where_signing_is_closed_a_draft_and_minutes_nobody_signs(self, world: Signing, monkeypatch: pytest.MonkeyPatch) -> None:
    draft = await world.meeting()
    assert (await request_meeting_signatures(world.ctx, draft)).code == "CORPORATE_MEETING_NOT_HELD"
    nobody = await _held(world, place="utan undertecknare")
    assert (await request_meeting_signatures(world.ctx, nobody)).code == "CORPORATE_MEETING_SIGNERS_MISSING"

    async def closed(*_args: Any, **_kwargs: Any) -> str:
      return "SIGNING_UNAVAILABLE"

    monkeypatch.setattr(requests, "signing_start_refusal", closed)
    assert (await request_meeting_signatures(world.ctx, draft)).code == "SIGNING_UNAVAILABLE"
    assert world.asked_requests == []

  async def test_leaves_the_meeting_open_when_the_request_is_refused(self, world: Signing) -> None:
    meeting_id = await _held(world)
    world.created = refused("SIGNING_SIGNERS_INVALID")
    assert (await request_meeting_signatures(world.ctx, meeting_id)).code == "SIGNING_SIGNERS_INVALID"
    assert (await world.record(meeting_id))["signing_request_id"] is None


class TestFollowsItsSigningRequest:
  async def _out(self, world: Signing, **request: Any) -> tuple[str, str]:
    meeting_id, request_id = await _held(world), await world.signing_request(**request)
    await world.set(meeting_id, "signing_request_id = CAST(:r AS uuid)", r=request_id)
    return meeting_id, request_id

  async def _signer(self, world: Signing, request_id: str, position: int, name: str, bankid: tuple[str, str] | None) -> None:
    given, surname = bankid or (None, None)
    # Only record_signing_signature signs a signer: seeded with the signer guards off.
    await world.session.execute(text("SET LOCAL session_replication_role = replica"))
    await world.rows(
      """INSERT INTO signing_request_signers
          (company_id, signing_request_id, position, name, token_hash, status, signed_at, bankid_given_name, bankid_surname, user_visible_data)
        VALUES (:c, CAST(:r AS uuid), :p, :n, :t, CASE WHEN CAST(:g AS text) IS NULL THEN 'pending' ELSE 'signed' END,
          CASE WHEN CAST(:g AS text) IS NOT NULL THEN now() END, :g, :s, 'x') RETURNING id""",
      r=request_id,
      p=position,
      n=name,
      t=f"{position}".rjust(64, "0"),
      g=given,
      s=surname,
    )
    await world.session.execute(text("SET LOCAL session_replication_role = origin"))

  async def test_signs_the_minutes_with_the_bankid_names_when_the_request_completes(self, world: Signing) -> None:
    meeting_id, request_id = await self._out(world, status="completed")
    await self._signer(world, request_id, 2, "Bo", None)
    await self._signer(world, request_id, 1, "Anna", ("Anna Maria", "Ek"))
    record = await sync_meeting_signing(world.ctx, await world.record(meeting_id))
    assert (record["status"], record["signature_names"], record["signed_document_id"]) == ("signed", "Anna Maria Ek, Bo", None)
    # The deadline of the minutes goes; the changed board is still to be reported.
    assert set(await world.reminders(meeting_id)) == {"bolagsverket"}
    assert record == await world.record(meeting_id)
    assert await sync_meeting_signing(world.ctx, record) == record

    sealed = await world.document()
    await world.rows("UPDATE signing_requests SET signed_document_id = :d WHERE id = CAST(:r AS uuid) RETURNING id", d=sealed, r=request_id)
    assert (await sync_meeting_signing(world.ctx, record))["signed_document_id"] == str(sealed)

  async def test_stays_held_while_a_role_is_refused(self, world: Signing) -> None:
    meeting_id, _ = await self._out(world, status="completed")
    world.added = refused("BOLAGET_PARTY_NOT_FOUND")
    assert (await sync_meeting_signing(world.ctx, await world.record(meeting_id)))["status"] == "held"
    assert (await world.record(meeting_id))["status"] == "held"

  @pytest.mark.parametrize("request_", [{"status": "declined"}, {"status": "cancelled"}, {"expires": "-1 day"}])
  async def test_opens_the_minutes_again_when_the_request_ends_unsigned(self, world: Signing, request_: dict[str, str]) -> None:
    meeting_id, _ = await self._out(world, **request_)
    record = await sync_meeting_signing(world.ctx, await world.record(meeting_id))
    assert (record["status"], record["signing_request_id"]) == ("held", None)

  async def test_waits_while_the_request_is_open(self, world: Signing) -> None:
    meeting_id, request_id = await self._out(world)
    assert (await sync_meeting_signing(world.ctx, await world.record(meeting_id)))["signing_request_id"] == request_id

  async def test_leaves_the_meeting_as_it_was_for_a_reader_who_may_not_write(self, world: Signing) -> None:
    meeting_id, _ = await self._out(world, status="completed")
    before = await world.record(meeting_id)
    await refuse_writes(world.session, "corporate_meetings")
    assert await sync_meeting_signing(world.ctx, before) == before
    assert await world.record(meeting_id) == before
