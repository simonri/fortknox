"""Port of src/lib/signing/__tests__/ceremony.test.ts (49): the signer's side of a signing request on real rows, so every guard on the
signer, the session, the lease and the request is PostgreSQL's own, and record_signing_signature is the ported one. BankID is the
registry's tic services, faked; the seal is stubbed (test_signing_seal.py tests it)."""

import base64
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.auth import bankid
from api.bookkeeping.journal_rpc import RpcError
from api.companies import branding
from api.customers.personal_number_shape import mask_personnummer
from api.events.bus import event_bus
from api.settings import settings
from api.signing import bankid_provider, ceremony, repository, tokens
from api.signing.bankid_provider import BankIdSigningFailure, BankIdSignPoll, BankIdSignStarted, CollectedBankIdSignature
from api.signing.ceremony import ResolvedSigner, SignerScope
from api.signing.seal import SealedCopies
from api.signing.seal import seal_signing_request as SEAL_SIGNING_REQUEST
from api.signing.visible_data import SignedPayload, build_user_non_visible_data
from api.tests.annual_report.versions import ReportVersions
from api.tests.corporate.conftest import done, refused
from api.tests.corporate.signing_world import BANKID_TEST_KEY, PN
from api.tests.fixtures.pg import Seeded, insert_company, insert_company_member, insert_document, insert_fiscal_period, insert_user
from api.tests.reconciliation.conftest import Recorder
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs
from structlog.typing import EventDict

pytestmark = pytest.mark.asyncio

SHA = "ab" * 32
SESSION = "sess-1"
VISIBLE = "# Signera dokument\n\nJag signerar *Hyresavtal* för Bolaget AB."
STARTED = BankIdSignStarted("sess-new", "auto-1", "qr-1", "secret-1", "2026-10-25T10:03:00.000Z")
CLOSED, NOT_PENDING = refused("SIGNING_REQUEST_CLOSED"), refused("SIGNING_SIGNER_NOT_PENDING")
MASK_CHECK = "signing_signer_private_personnummer_masked_check"


def b64(value: str) -> str:
  return base64.b64encode(value.encode()).decode()


class World:
  """Anna, asked by Karin to sign Bolaget AB's Hyresavtal, with a BankID signing in progress."""

  def __init__(self, session: AsyncSession, now: datetime) -> None:
    self.session, self.now, self.ms = session, now, now.timestamp() * 1000
    self.seeded = Seeded(UUID(int=0), UUID(int=0), UUID(int=0))
    self.document_id = self.request_id = self.signer_id = UUID(int=0)
    self.token = tokens.generate_signing_token().token
    self.start, self.poll, self.cancel, self.seal = Recorder(STARTED), Recorder(), Recorder(), Recorder(SealedCopies("signed-doc", "evidence-doc"))
    self.services: dict[str, Any] = dict(zip(bankid_provider.SERVICE_KEYS, (self.start, self.poll, self.cancel), strict=True))
    self.log = structlog.get_logger("test.signing")

  def at(self, **delta: float) -> datetime:
    return self.now + timedelta(**delta)

  async def sql(self, statement: str, **params: Any) -> Any:
    return await self.session.execute(text(statement), params)

  async def insert(self, table: str, **row: Any) -> UUID:
    row = {"id": uuid4(), "company_id": self.seeded.company_id, **row}
    await self.sql(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join(f':{c}' for c in row)})", **row)
    row_id: UUID = row["id"]
    return row_id

  async def request(self, **columns: Any) -> UUID:
    row = {
      "created_by": self.seeded.user_id,
      "created_via": "app",
      "document_id": self.document_id,
      "document_sha256": SHA,
      "title": "Hyresavtal",
      "created_at": self.at(days=-1),
      "expires_at": self.at(days=14),
    }
    return await self.insert("signing_requests", **{**row, **columns})

  async def signer(self, *, running: str | None = SESSION, started: datetime | None = None, **columns: Any) -> UUID:
    row = {"signing_request_id": self.request_id, "position": 1, "name": "Anna Andersson", "token_hash": tokens.generate_signing_token().hash}
    session = {"bankid_session_id": running, "bankid_session_started_at": (started or self.at(seconds=-30)) if running else None}
    self.signer_id = await self.insert("signing_request_signers", **{**row, **session, **columns})
    return self.signer_id

  async def scope(self, signer_id: UUID | None = None, *, request: dict[str, Any] | None = None, signer: dict[str, Any] | None = None) -> SignerScope:
    """The signer's rows as the server reads them now, with what the case changes in them."""
    signer_row = await repository.signer_by_id(self.session, str(signer_id or self.signer_id))
    assert signer_row is not None
    request_row = await repository.request_by_id(self.session, signer_row["signing_request_id"])
    assert request_row is not None
    return SignerScope(self.session, {**request_row, **(request or {})}, {**signer_row, **(signer or {})}, self.log)

  async def row(self, table: str = "signing_request_signers", row_id: UUID | None = None) -> dict[str, Any]:
    result = await self.sql(f"SELECT * FROM {table} WHERE {'signer_id' if table.endswith('private') else 'id'} = :id", id=row_id or self.signer_id)
    row = result.mappings().one_or_none()
    return dict(row) if row else {}

  async def ended_with(self, code: str | None) -> None:
    row = await self.row()
    assert (row["status"], row["bankid_session_id"], row["poll_lease_until"], row["last_error_code"]) == ("pending", None, None, code)
    assert await self.row("signing_signer_private") == {}
    assert await self.session.scalar(text("SELECT count(*) FROM bankid_consumed_sessions")) == 0

  async def annual_report(self, status: str = "ready_for_signature") -> tuple[UUID, UUID, str]:
    """The request is the board's årsredovisning: its version, Anna's slot and the version's content hash."""
    versions = ReportVersions(self.session, self.seeded)
    version_id = await versions.add()
    slot_id = await versions.slot(version_id)
    self.request_id = await self.request(annual_report_version_id=version_id, title="Årsredovisning 2026")
    await self.signer(annual_report_signature_id=slot_id, role_label="Styrelseledamot")
    if status != "ready_for_signature":
      await self.sql("UPDATE annual_report_versions SET status = :s WHERE id = :v", s=status, v=version_id)
    return version_id, slot_id, f"{1:064}"

  def payload(self, scope: SignerScope, **overrides: Any) -> str:
    bound: SignedPayload = {"v": 1, "kind": "accounted.signing", "request": scope.request["id"], "signer": scope.signer["id"], "sha256": SHA}
    return build_user_non_visible_data({**bound, **overrides})

  def complete(self, non_visible: str, visible: str | None = VISIBLE, *, given_name: str = "Anna") -> CollectedBankIdSignature:
    """BankID answers a collected signature over `non_visible`, carrying `visible` as the text the app showed."""
    shown = "" if visible is None else f'<usrVisibleData charset="UTF-8" visible="wysiwys">{b64(visible)}</usrVisibleData>'
    data = f"<bankIdSignedData>{shown}<usrNonVisibleData>{b64(non_visible)}</usrNonVisibleData></bankIdSignedData>"
    signature = CollectedBankIdSignature(
      personal_number=PN,
      given_name=given_name,
      surname="Andersson",
      name=f"{given_name} Andersson",
      completed_at=self.at(seconds=-2).isoformat(),
      signature_xml=b64(f'<?xml version="1.0"?><Signature><Object>{data}</Object></Signature>'),
      ocsp_response=b64("ocsp-response"),
    )
    self.poll.result = BankIdSignPoll("complete", signature=signature)
    return signature


@pytest_asyncio.fixture
async def world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> World:
  branding.clear_brand_cache()
  monkeypatch.setattr(settings, "BANKID_ENCRYPTION_KEY", BANKID_TEST_KEY)
  monkeypatch.setattr(bankid, "is_bankid_enabled", lambda: True)
  world = World(session, datetime.now(UTC))
  monkeypatch.setattr(bankid_provider, "extension_registry", SimpleNamespace(get=lambda key: SimpleNamespace(id=key, services=world.services)))
  monkeypatch.setattr(ceremony.seal, "seal_signing_request", world.seal)
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, name="Bolaget AB")
  await insert_company_member(session, company_id, user_id, "owner")
  world.seeded = Seeded(user_id, company_id, await insert_fiscal_period(session, user_id, company_id))
  await world.sql("INSERT INTO profiles (id, email, full_name) VALUES (:u, 'karin@example.se', 'Karin Byråsson')", u=user_id)
  await world.sql("DELETE FROM company_settings WHERE company_id = :c", c=company_id)
  await world.sql("INSERT INTO company_settings (company_id, logo_url) VALUES (:c, 'https://cdn.example.test/bolaget.png')", c=company_id)
  world.document_id = await insert_document(session, world.seeded, None)
  await world.sql("UPDATE document_attachments SET file_name = 'hyresavtal.pdf' WHERE id = :d", d=world.document_id)
  world.request_id = await world.request()
  await world.signer(token_hash=tokens.hash_signing_token(world.token), email="anna@example.se")
  return world


def logged(logs: list[EventDict], message: str) -> list[EventDict]:
  return [entry for entry in logs if entry["event"] == message]


class TestResolveSigner:
  async def test_refuses_a_malformed_token_without_reading_anything(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(repository, "signer_by_token_hash", None)
    assert await ceremony.resolve_signer_by_token(session, "short") == "invalid_format"

  async def test_looks_the_signer_up_by_the_token_hash_never_the_clear_token(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    lookup = Recorder(None)
    monkeypatch.setattr(repository, "signer_by_token_hash", lookup)
    assert await ceremony.resolve_signer_by_token(world.session, world.token) == "not_found"
    assert [args[1:] for args, _ in lookup.calls] == [(tokens.hash_signing_token(world.token),)]

  async def test_answers_not_found_when_the_company_is_archived(self, world: World) -> None:
    await world.sql("UPDATE companies SET archived_at = now() WHERE id = :c", c=world.seeded.company_id)
    assert await ceremony.resolve_signer_by_token(world.session, world.token) == "not_found"

  async def test_answers_not_found_when_the_request_is_gone(self, world: World) -> None:
    await world.sql("DELETE FROM signing_requests WHERE id = :r", r=world.request_id)
    assert await ceremony.resolve_signer_by_token(world.session, world.token) == "not_found"

  async def test_answers_the_signer_and_the_request(self, world: World) -> None:
    resolved = await ceremony.resolve_signer_by_token(world.session, world.token)
    assert isinstance(resolved, ResolvedSigner)
    assert (resolved.request["id"], resolved.signer["id"]) == (str(world.request_id), str(world.signer_id))

  async def test_answers_not_signer_for_a_signer_addressed_to_someone_else(self, world: World) -> None:
    assert await ceremony.resolve_member_signer(world.session, str(world.signer_id), str(world.seeded.user_id)) == "not_signer"
    other = await world.signer(position=2, user_id=world.seeded.user_id)
    assert await ceremony.resolve_member_signer(world.session, str(other), str(uuid4())) == "not_signer"

  async def test_answers_the_members_own_signer_and_not_found_for_an_unknown_one(self, world: World) -> None:
    user_id = str(world.seeded.user_id)
    own = await world.signer(position=2, user_id=world.seeded.user_id)
    resolved = await ceremony.resolve_member_signer(world.session, str(own), user_id)
    assert isinstance(resolved, ResolvedSigner)
    assert (resolved.signer["id"], resolved.signer["user_id"]) == (str(own), user_id)
    assert await ceremony.resolve_member_signer(world.session, str(uuid4()), user_id) == "not_found"


class TestDescribeForSigner:
  async def test_shows_the_document_who_sends_it_the_signer_and_everyone_asked_without_an_address_or_a_personnummer(self, world: World) -> None:
    anna = world.signer_id
    erik = await world.signer(position=2, name="Erik Eriksson", running="sess-erik")
    scope = await world.scope(erik)
    world.complete(world.payload(scope), given_name="Erik")
    signed = await ceremony.poll_signature(scope, world.ms)
    scope = await world.scope(anna, request={"message": "Hej"}, signer={"role_label": "VD", "lock_kind": "personnummer"})
    page = await ceremony.describe_for_signer(scope, world.ms)
    assert page == {
      "request": {
        "title": "Hyresavtal",
        "message": "Hej",
        "company_name": "Bolaget AB",
        "logo_url": "https://cdn.example.test/bolaget.png",
        "platform_name": "Fortknox",
        "requester": "Karin Byråsson",
        "sent_at": scope.request["created_at"],
        "file_name": "hyresavtal.pdf",
        "sha256": SHA,
        "state": "open",
        "expires_at": scope.request["expires_at"],
        "signed_copy": False,
      },
      "signer": {
        "position": 1,
        "name": "Anna Andersson",
        "role_label": "VD",
        "status": "pending",
        "signed_at": None,
        "bankid_name": None,
        "locked": True,
        "last_error_code": None,
      },
      "signers": [
        {"position": 1, "name": "Anna Andersson", "role_label": None, "status": "pending", "signed_at": None},
        {"position": 2, "name": "Erik Eriksson", "role_label": None, "status": "signed", "signed_at": signed.data["signed_at"]},
      ],
    }
    assert "anna@example.se" not in json.dumps(page)
    theirs = await ceremony.describe_for_signer(await world.scope(erik), world.ms)
    assert (theirs["signer"]["status"], theirs["signer"]["bankid_name"], theirs["signer"]["locked"]) == ("signed", "Erik Andersson", False)

  async def test_draws_initials_for_a_company_without_a_logo_and_names_the_brand_as_the_platform(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.sql("UPDATE company_settings SET logo_url = NULL WHERE company_id = :c", c=world.seeded.company_id)
    asked: list[Any] = []

    async def brand(company_id: Any, **_: Any) -> Any:
      asked.append(str(company_id))
      return SimpleNamespace(logo_url=None, platform_name="Byrån Ekonomi")

    assert (await ceremony.describe_for_signer(await world.scope(), world.ms))["request"]["logo_url"] is None
    monkeypatch.setattr(ceremony, "signing_sender_brand", brand)
    page = await ceremony.describe_for_signer(await world.scope(), world.ms)
    assert (page["request"]["logo_url"], page["request"]["platform_name"], asked) == (None, "Byrån Ekonomi", [str(world.seeded.company_id)])

  async def test_reads_an_open_request_past_its_expiry_as_expired(self, world: World) -> None:
    page = await ceremony.describe_for_signer(await world.scope(), world.ms + 15 * 86_400_000)
    assert page["request"]["state"] == "expired"

  async def test_offers_the_signed_copy_only_once_the_request_is_completed_and_sealed(self, world: World) -> None:
    await world.sql("UPDATE signing_requests SET status = 'completed', completed_at = now() WHERE id = :r", r=world.request_id)
    assert (await ceremony.describe_for_signer(await world.scope(), world.ms))["request"]["signed_copy"] is False
    await world.sql("UPDATE signing_requests SET signed_document_id = :d WHERE id = :r", r=world.request_id, d=world.document_id)
    page = await ceremony.describe_for_signer(await world.scope(), world.ms)
    assert (page["request"]["state"], page["request"]["signed_copy"]) == ("completed", True)


async def start(world: World, scope: SignerScope | None = None) -> Any:
  return await ceremony.start_signature(scope or await world.scope(), end_user_ip="203.0.113.9", user_agent="Browser/1.0", now=world.ms)


class TestStartSignature:
  def sent(self, world: World) -> Any:
    return world.start.calls[-1][0][0]

  async def test_refuses_a_closed_or_expired_request_and_a_signer_who_is_not_pending_without_asking_bankid(self, world: World) -> None:
    for changed in ({"status": "cancelled"}, {"status": "completed"}, {"expires_at": world.at(seconds=-1).isoformat()}):
      assert await start(world, await world.scope(request=changed)) == CLOSED
    assert await start(world, await world.scope(signer={"status": "declined"})) == NOT_PENDING
    assert world.start.calls == []

  async def test_refuses_a_second_start_within_three_seconds_of_the_last(self, world: World) -> None:
    await world.signer(position=2, started=world.at(seconds=-1))
    assert await start(world) == refused("SIGNING_RATE_LIMITED")
    assert world.start.calls == []
    await world.signer(position=3, started=world.at(seconds=-4))
    assert (await start(world)).ok

  async def test_answers_signing_unavailable_when_no_bankid_provider_is_wired(self, world: World) -> None:
    world.services.clear()
    assert await start(world) == refused("SIGNING_UNAVAILABLE")

  async def test_refuses_an_arsredovisning_request_whose_version_stopped_waiting_for_signatures(self, world: World) -> None:
    await world.annual_report("superseded")
    assert await start(world) == refused("SIGNING_SUBJECT_CHANGED")
    gone = await world.scope(request={"annual_report_version_id": str(uuid4())})
    assert await start(world, gone) == refused("SIGNING_SUBJECT_CHANGED")
    assert world.start.calls == []

  async def test_starts_an_unlocked_signer_without_a_personnummer_showing_the_document_and_binding_its_hash_and_the_ids(self, world: World) -> None:
    await world.signer(position=2, running=None)
    assert await start(world) == done(
      {"auto_start_token": "auto-1", "qr_start_token": "qr-1", "qr_start_secret": "secret-1", "expires_at": "2026-10-25T10:03:00.000Z"}
    )
    sent = self.sent(world)
    assert (sent.end_user_ip, sent.user_agent, sent.personal_number) == ("203.0.113.9", "Browser/1.0", None)
    assert json.loads(sent.user_non_visible_data) == {
      "v": 1, "kind": "accounted.signing", "request": str(world.request_id), "signer": str(world.signer_id), "sha256": SHA,
    }  # fmt: skip
    for line in ("Jag signerar *Hyresavtal* för Bolaget AB.", "+ Undertecknare: Anna Andersson", "+ Fil: hyresavtal.pdf"):
      assert line in sent.user_visible_data
    assert f"+ Kontrollsumma (SHA-256): {SHA[:16]}" in sent.user_visible_data
    assert world.cancel.calls == []

  async def test_stores_the_new_session_on_the_signer(self, world: World) -> None:
    await world.sql("UPDATE signing_request_signers SET poll_lease_until = now(), last_error_code = 'SIGNING_SIGNER_MISMATCH' WHERE id = :s", s=world.signer_id)
    await start(world)
    row = await world.row()
    assert (row["bankid_session_id"], row["poll_lease_until"], row["last_error_code"]) == ("sess-new", None, None)
    assert abs(row["bankid_session_started_at"] - world.now) < timedelta(milliseconds=1)

  async def test_an_arsredovisning_carries_its_content_hash_and_says_what_the_board_member_signs(self, world: World) -> None:
    _, _, content_hash = await world.annual_report()
    assert (await start(world)).ok
    sent = self.sent(world)
    assert json.loads(sent.user_non_visible_data)["content_hash"] == content_hash
    statement = "Jag skriver under årsredovisningen för Bolaget AB för räkenskapsåret 2026-01-01 till 2026-12-31 som styrelseledamot."
    assert statement in sent.user_visible_data

  async def test_locks_a_personnummer_signer_to_the_number_on_the_private_table_and_never_logs_it(self, world: World) -> None:
    await world.signer(position=2, running=None, lock_kind="personnummer")
    await world.sql(
      """INSERT INTO signing_signer_private (signer_id, company_id, lock_personnummer_hash, lock_personnummer_encrypted) VALUES (:s, :c, :h, :e)""",
      s=world.signer_id, c=world.seeded.company_id, h=bankid.hash_personal_number(PN), e=bankid.encrypt_personal_number(PN),
    )  # fmt: skip
    with capture_logs() as logs:
      assert (await start(world)).ok
    assert self.sent(world).personal_number == PN
    assert PN not in repr(logs) and PN not in repr(self.sent(world))

  async def test_refuses_a_personnummer_signer_whose_lock_is_gone(self, world: World) -> None:
    await world.signer(position=2, running=None, lock_kind="personnummer")
    assert await start(world) == refused("SIGNING_SIGNER_MISMATCH")
    assert world.start.calls == []

  async def test_locks_a_member_to_their_own_bankid_login_and_refuses_one_without_a_login(self, world: World) -> None:
    await world.signer(position=2, running=None, lock_kind="member", user_id=world.seeded.user_id)
    assert await start(world) == refused("SIGNING_SIGNER_MISMATCH")
    assert world.start.calls == []
    await world.sql(
      "INSERT INTO bankid_identities (user_id, personal_number_hash, personal_number_enc) VALUES (:u, :h, :e)",
      u=world.seeded.user_id, h=bankid.hash_personal_number(PN), e=bankid.encrypt_personal_number(PN),
    )  # fmt: skip
    assert (await start(world)).ok
    assert self.sent(world).personal_number == PN

  async def test_cancels_the_session_already_running_before_it_starts_the_new_one(self, world: World) -> None:
    order: list[str] = []

    async def cancel(session_id: str) -> None:
      order.append(f"cancel {session_id}")
      raise RuntimeError("TIC said no")

    async def start_new(_: Any) -> BankIdSignStarted:
      order.append("start")
      return STARTED

    world.services.update(cancelBankIdSignature=cancel, startBankIdSignature=start_new)
    assert (await start(world)).ok
    assert order == [f"cancel {SESSION}", "start"]

  @pytest.mark.parametrize(
    ("code", "answer"),
    [
      ("RATE_LIMITED", refused("SIGNING_RATE_LIMITED")),
      ("NOT_CONFIGURED", refused("SIGNING_UNAVAILABLE")),
      ("TIMEOUT", refused("SIGNING_PROVIDER_ERROR", details={"provider_code": "TIMEOUT"})),
      ("PROVIDER_ERROR", refused("SIGNING_PROVIDER_ERROR", details={"provider_code": "PROVIDER_ERROR"})),
    ],
  )
  async def test_maps_a_provider_refusal_and_stores_no_session(self, world: World, code: Any, answer: Any) -> None:
    await world.signer(position=2, running=None)
    world.start.result = BankIdSigningFailure(code, 503)
    with capture_logs() as logs:
      assert await start(world) == answer
    assert (await world.row())["bankid_session_id"] is None
    assert [entry["signerId"] for entry in logged(logs, "signing start refused by the provider")] == [str(world.signer_id)]

  async def test_stops_the_new_session_when_the_signer_stopped_being_pending_meanwhile(self, world: World) -> None:
    await world.signer(position=2, running=None)
    scope = await world.scope()
    await world.sql("UPDATE signing_request_signers SET status = 'declined', declined_at = now() WHERE id = :s", s=world.signer_id)
    assert await start(world, scope) == NOT_PENDING
    assert world.cancel.calls == [(("sess-new",), {})]


class TestPollSignature:
  async def poll(self, world: World, scope: SignerScope | None = None) -> Any:
    return await ceremony.poll_signature(scope or await world.scope(), world.ms)

  async def test_answers_signed_for_a_signer_who_already_signed_without_asking_bankid(self, world: World) -> None:
    signed = {"status": "signed", "signed_at": "2026-10-24T10:00:00.000Z"}
    for request, completed in (("open", False), ("completed", True)):
      scope = await world.scope(request={"status": request}, signer=signed)
      assert await self.poll(world, scope) == done({"state": "signed", "signed_at": "2026-10-24T10:00:00.000Z", "completed": completed})
    assert world.poll.calls == []

  async def test_refuses_a_request_that_closed(self, world: World) -> None:
    assert await self.poll(world, await world.scope(request={"status": "declined"})) == CLOSED
    assert world.poll.calls == []

  async def test_is_idle_without_a_session_and_writes_nothing(self, world: World) -> None:
    await world.signer(position=2, running=None)
    before = await world.row()
    assert await self.poll(world) == done({"state": "idle"})
    assert (await world.row(), world.poll.calls) == (before, [])

  async def test_takes_a_ten_second_lease_that_holds_every_other_poll_back(self, world: World) -> None:
    leases: list[Any] = []
    scope = await world.scope()

    async def poll(session_id: str) -> BankIdSignPoll:
      leases.append((await world.row())["poll_lease_until"])
      if len(leases) == 1:
        # The other tab polls while TIC answers this one.
        assert await self.poll(world, scope) == done({"state": "pending", "hint_code": None, "qr_start_token": None, "qr_start_secret": None})
        late = await ceremony.poll_signature(scope, world.ms + 10_001)
        assert late.data["hint_code"] == "started"
      return BankIdSignPoll("pending", hint_code="started")

    world.services["pollBankIdSignature"] = poll
    assert (await self.poll(world, scope)).ok
    assert len(leases) == 2
    assert abs(leases[0] - world.at(seconds=10)) < timedelta(milliseconds=1)

  async def test_a_poll_of_a_session_that_was_replaced_takes_no_lease(self, world: World) -> None:
    scope = await world.scope()
    await world.sql("UPDATE signing_request_signers SET bankid_session_id = 'sess-newer' WHERE id = :s", s=world.signer_id)
    assert (await self.poll(world, scope)).data["state"] == "pending"
    assert (world.poll.calls, (await world.row())["poll_lease_until"]) == ([], None)

  async def test_passes_the_hint_and_the_qr_tokens_on_while_bankid_is_pending_and_lets_the_lease_go(self, world: World) -> None:
    world.poll.result = BankIdSignPoll("pending", "outstandingTransaction", "qr-2", "secret-2")
    assert await self.poll(world) == done({"state": "pending", "hint_code": "outstandingTransaction", "qr_start_token": "qr-2", "qr_start_secret": "secret-2"})
    assert world.poll.calls == [((SESSION,), {})]
    row = await world.row()
    assert (row["bankid_session_id"], row["poll_lease_until"]) == (SESSION, None)

  @pytest.mark.parametrize(
    ("answer", "hint", "code"),
    [
      (BankIdSignPoll("failed", hint_code="userCancel"), "userCancel", None),
      (BankIdSignPoll("cancelled"), None, None),
      (BankIdSignPoll("gone"), None, "SIGNING_EVIDENCE_INCOMPLETE"),
    ],
  )
  async def test_ends_the_session_when_bankid_failed_was_cancelled_or_is_gone(self, world: World, answer: Any, hint: Any, code: Any) -> None:
    world.poll.result = answer
    assert await self.poll(world) == done({"state": "failed", "hint_code": hint, "code": code})
    await world.ended_with(None)

  async def test_maps_a_provider_failure_and_lets_the_lease_go(self, world: World) -> None:
    world.poll.result = BankIdSigningFailure("TIMEOUT")
    assert await self.poll(world) == refused("SIGNING_PROVIDER_ERROR", details={"provider_code": "TIMEOUT"})
    row = await world.row()
    assert (row["bankid_session_id"], row["poll_lease_until"]) == (SESSION, None)

  @pytest.mark.parametrize("changed", [{"sha256": "ef" * 32}, {"signer": "another-signer"}, {"request": "another-request"}, None])
  async def test_refuses_a_completed_signature_that_does_not_bind_this_document_and_signer_and_records_nothing(self, world: World, changed: Any) -> None:
    world.complete(world.payload(await world.scope(), **changed) if changed else "not our payload")
    with capture_logs() as logs:
      assert await self.poll(world) == refused("SIGNING_SIGNATURE_UNBOUND")
    await world.ended_with("SIGNING_SIGNATURE_UNBOUND")
    assert world.seal.calls == []
    unbound = logged(logs, "BankID signature does not bind the signing payload")
    assert [(entry["log_level"], entry["signerId"]) for entry in unbound] == [("error", str(world.signer_id))]

  async def test_refuses_an_arsredovisning_signature_that_does_not_carry_the_versions_content_hash(self, world: World) -> None:
    await world.annual_report()
    world.complete(world.payload(await world.scope()))
    assert await self.poll(world) == refused("SIGNING_SIGNATURE_UNBOUND")

  async def test_an_arsredovisning_signature_fills_the_board_members_slot(self, world: World) -> None:
    version_id, slot_id, content_hash = await world.annual_report()
    world.complete(world.payload(await world.scope(), content_hash=content_hash))
    answer = await self.poll(world)
    assert (answer.ok, answer.data["completed"]) == (True, True)
    slot = await world.row("arsredovisning_signature_requests", slot_id)
    signed_at = (await world.row())["signed_at"]
    assert (slot["status"], slot["signing_method"], slot["signed_at"]) == ("signed", "bankid", signed_at)
    assert slot["evidence_reference"] == f"receipt:signing/{world.request_id}/{world.signer_id}"
    data = slot["bankid_signature_data"]
    assert datetime.fromisoformat(data.pop("completed_at")) == world.at(seconds=-2)
    assert data == {
      "signing_request_id": str(world.request_id), "signing_signer_id": str(world.signer_id),
      "given_name": "Anna", "surname": "Andersson", "document_sha256": SHA,
    }  # fmt: skip
    assert (await world.row("annual_report_versions", version_id))["status"] == "signed"

  async def test_refuses_an_arsredovisning_signature_whose_bankid_name_is_not_the_slots(self, world: World) -> None:
    _, _, content_hash = await world.annual_report()
    world.complete(world.payload(await world.scope(), content_hash=content_hash), given_name="Berit")
    details = {"bankid_name": "Berit Andersson", "slot_name": "Anna Andersson"}
    assert await self.poll(world) == refused("SIGNING_NAME_MISMATCH", details=details)
    await world.ended_with("SIGNING_NAME_MISMATCH")

  async def test_refuses_when_the_arsredovisning_version_changed_while_the_signer_signed(self, world: World) -> None:
    _, _, content_hash = await world.annual_report("superseded")
    world.complete(world.payload(await world.scope(), content_hash=content_hash))
    assert await self.poll(world) == refused("SIGNING_SUBJECT_CHANGED")
    await world.ended_with("SIGNING_SUBJECT_CHANGED")

  async def test_refuses_a_bound_signature_that_carries_no_visible_text(self, world: World) -> None:
    world.complete(world.payload(await world.scope()), None)
    assert await self.poll(world) == refused("SIGNING_EVIDENCE_INCOMPLETE")
    await world.ended_with("SIGNING_EVIDENCE_INCOMPLETE")

  async def test_records_a_bound_signature_the_personnummer_hashed_and_masked_never_in_clear(self, world: World) -> None:
    await world.signer(position=2, running="sess-2")
    signature = world.complete(world.payload(await world.scope()))
    emitted: list[Any] = []

    async def heard(payload: Any, *_: Any) -> None:
      emitted.append(payload)

    unsubscribe = event_bus.on("signing.signer_signed", heard)
    try:
      with capture_logs() as logs:
        answer = await self.poll(world)
    finally:
      unsubscribe()
    row, private = await world.row(), await world.row("signing_signer_private")
    assert (answer.data["state"], answer.data["completed"]) == ("signed", False)
    assert datetime.fromisoformat(answer.data["signed_at"]) == row["signed_at"] == world.at(seconds=-2)
    assert {key: row[key] for key in ("status", "bankid_given_name", "bankid_surname", "user_visible_data", "poll_lease_until", "last_error_code")} == {
      "status": "signed", "bankid_given_name": "Anna", "bankid_surname": "Andersson", "user_visible_data": VISIBLE,
      "poll_lease_until": None, "last_error_code": None,
    }  # fmt: skip
    # The app's one display form: the birth date, never the last four.
    assert {key: private[key] for key in ("bankid_personnummer_hash", "personnummer_masked", "signature_xml", "ocsp_response", "bankid_session_id")} == {
      "bankid_personnummer_hash": bankid.hash_personal_number(PN), "personnummer_masked": "19900101-XXXX",
      "signature_xml": signature.signature_xml, "ocsp_response": signature.ocsp_response, "bankid_session_id": "sess-2",
    }  # fmt: skip
    assert PN not in repr((row, private, logs, answer))
    assert [(e.signer_id, e.position, e.signed_at) for e in emitted] == [(str(world.signer_id), 2, answer.data["signed_at"])]
    assert (await world.row("signing_requests", world.request_id))["status"] == "open"
    assert world.seal.calls == []

  async def test_writes_a_mask_the_database_accepts(self, world: World) -> None:
    accepted = text("""SELECT (regexp_match(pg_get_constraintdef(oid), '~ ''(.+)''::text'))[1] FROM pg_constraint WHERE conname = :n""")
    pattern = await world.session.scalar(accepted, {"n": MASK_CHECK})

    async def accepts(mask: str) -> bool:
      return bool(await world.session.scalar(text("SELECT CAST(:m AS text) ~ :p"), {"m": mask, "p": pattern}))

    for personal_number in (PN, "9001011239", "19900101-1239", "not a number", ""):
      assert await accepts(mask_personnummer(personal_number))
    # Signatures recorded before keep theirs, and a number in clear is never a mask.
    assert await accepts("XXXXXXXX-1239")
    for clear in (PN, "19900101-1239", "900101-1239"):
      assert not await accepts(clear)

  async def refuse_masks(self, world: World, name: str, condition: str) -> None:
    await world.sql(f"ALTER TABLE signing_signer_private DROP CONSTRAINT {MASK_CHECK}")
    await world.sql(f"ALTER TABLE signing_signer_private ADD CONSTRAINT {name} CHECK ({condition})")

  async def test_never_loses_a_signature_to_the_mask(self, world: World) -> None:
    await self.refuse_masks(world, MASK_CHECK, r"personnummer_masked ~ '^X{6,8}-[0-9]{4}$'")
    world.complete(world.payload(await world.scope()))
    with capture_logs() as logs:
      assert (await self.poll(world)).data["state"] == "signed"
    assert (await world.row("signing_signer_private"))["personnummer_masked"] == "XXXXXXXX-1239"
    assert [entry["signerId"] for entry in logged(logs, "signing mask refused by the database: recorded with the earlier form")] == [str(world.signer_id)]
    assert PN not in repr(logs)

  async def test_still_fails_a_recording_the_database_refuses_for_any_other_reason_without_a_second_try(self, world: World) -> None:
    await self.refuse_masks(world, "another_check", "ocsp_response IS NULL")
    signature = world.complete(world.payload(await world.scope()))
    with capture_logs() as logs, pytest.raises(RpcError) as raised:
      await self.poll(world)
    assert raised.value.code == "23514"
    # Nothing a log or an error report prints of it quotes the row.
    assert (raised.value.__cause__, raised.value.__context__) == (None, None)
    assert signature.signature_xml not in str(raised.value)
    assert logged(logs, "signing mask refused by the database: recorded with the earlier form") == []
    await world.ended_with("SIGNING_RECORD_FAILED")

  async def test_seals_the_request_when_the_signature_was_the_last_one(self, world: World) -> None:
    world.complete(world.payload(await world.scope()))
    emitted: list[Any] = []

    async def heard(payload: Any, *_: Any) -> None:
      emitted.append(payload)

    unsubscribe = event_bus.on("signing.completed", heard)
    try:
      assert (await self.poll(world)).data["completed"] is True
    finally:
      unsubscribe()
    assert world.seal.calls == [((world.session, str(world.request_id), world.log), {})]
    request = await world.row("signing_requests", world.request_id)
    assert (request["status"], request["completed_at"] is not None) == ("completed", True)
    assert [(e.signed_document_id, e.evidence_document_id) for e in emitted] == [("signed-doc", "evidence-doc")]

  async def test_answers_signed_even_when_the_seal_fails(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def seal(session: AsyncSession, *_: Any) -> Any:
      await session.execute(text("SELECT 1 / 0"))

    # The real one's savepoint keeps the recorded signature.
    monkeypatch.setattr(ceremony.seal, "seal_signing_request", SEAL_SIGNING_REQUEST)
    monkeypatch.setattr(ceremony.seal, "_seal", seal)
    world.complete(world.payload(await world.scope()))
    with capture_logs() as logs:
      answer = await self.poll(world)
    assert (answer.data["state"], answer.data["completed"]) == ("signed", True)
    assert (await world.row())["status"] == "signed"
    failed = logged(logs, "signing request seal failed; retried on the next read")
    assert [entry["signingRequestId"] for entry in failed] == [str(world.request_id)]

  async def test_passes_on_the_recordings_refusal_and_ends_the_session_with_its_code(self, world: World) -> None:
    await world.signer(position=2, lock_kind="personnummer")
    await world.sql(
      "INSERT INTO signing_signer_private (signer_id, company_id, lock_personnummer_hash) VALUES (:s, :c, :h)",
      s=world.signer_id, c=world.seeded.company_id, h="0" * 64,
    )  # fmt: skip
    world.complete(world.payload(await world.scope()))
    assert await self.poll(world) == refused("SIGNING_SIGNER_MISMATCH")
    row = await world.row()
    assert (row["status"], row["bankid_session_id"], row["last_error_code"]) == ("pending", None, "SIGNING_SIGNER_MISMATCH")
    assert (await world.row("signing_signer_private"))["signature_xml"] is None
    assert world.seal.calls == []

  async def test_a_session_that_already_signed_signs_nothing_more(self, world: World) -> None:
    await world.sql("INSERT INTO bankid_consumed_sessions (session_id) VALUES (:s)", s=SESSION)
    world.complete(world.payload(await world.scope()))
    assert await self.poll(world) == refused("SIGNING_SESSION_CONSUMED")
    assert (await world.row())["status"] == "pending"

  async def test_ends_the_session_and_raises_when_the_slot_was_signed_another_way(self, world: World) -> None:
    _, slot_id, content_hash = await world.annual_report()
    scope = await world.scope()
    world.complete(world.payload(scope, content_hash=content_hash))
    # The slot signed on paper under the open BankID request, which the slot's own guard would refuse.
    await world.sql("ALTER TABLE arsredovisning_signature_requests DISABLE TRIGGER USER")
    await world.sql("UPDATE arsredovisning_signature_requests SET status = 'declined' WHERE id = :s", s=slot_id)
    await world.sql("ALTER TABLE arsredovisning_signature_requests ENABLE TRIGGER USER")
    with pytest.raises(RpcError, match="^SIGNING_SLOT_NOT_PENDING: "):
      await self.poll(world, scope)
    await world.ended_with("SIGNING_RECORD_FAILED")


class TestCancelSignatureSession:
  async def test_stops_the_running_session_at_bankid_and_on_the_signer(self, world: World) -> None:
    await world.sql("UPDATE signing_request_signers SET last_error_code = 'SIGNING_SIGNER_MISMATCH' WHERE id = :s", s=world.signer_id)
    assert await ceremony.cancel_signature_session(await world.scope()) == done({"cancelled": True})
    assert world.cancel.calls == [((SESSION,), {})]
    await world.ended_with(None)

  async def test_answers_the_same_without_a_session_and_for_a_signer_who_is_not_pending_writing_nothing(self, world: World) -> None:
    before = await world.row()
    assert await ceremony.cancel_signature_session(await world.scope(signer={"bankid_session_id": None})) == done({"cancelled": True})
    assert await ceremony.cancel_signature_session(await world.scope(signer={"status": "signed"})) == done({"cancelled": True})
    assert (world.cancel.calls, await world.row()) == ([], before)


class TestDeclineSignature:
  async def decline(self, world: World, scope: SignerScope | None = None, reason: str | None = None) -> Any:
    return await ceremony.decline_signature(scope or await world.scope(), reason=reason, now=world.ms)

  async def test_refuses_a_closed_request_and_a_signer_who_is_not_pending(self, world: World) -> None:
    assert await self.decline(world, await world.scope(request={"expires_at": world.at(seconds=-1).isoformat()})) == CLOSED
    assert await self.decline(world, await world.scope(signer={"status": "signed"})) == NOT_PENDING
    assert (await world.row("signing_requests", world.request_id))["status"] == "open"

  async def test_stops_the_running_session_closes_the_request_first_and_then_the_signer_with_the_reason(
    self, world: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    closed_first: list[str] = []
    decline_signer = repository.decline_signer

    async def spied(*args: Any) -> None:
      closed_first.append((await world.row("signing_requests", world.request_id))["status"])
      await decline_signer(*args)

    monkeypatch.setattr(repository, "decline_signer", spied)
    assert await self.decline(world, reason="  Fel belopp i avtalet  ") == done({"declined": True})
    assert world.cancel.calls == [((SESSION,), {})]
    # The request is closed before the signer, record_signing_signature's lock order.
    assert closed_first == ["declined"]
    row, request = await world.row(), await world.row("signing_requests", world.request_id)
    assert {key: row[key] for key in ("status", "decline_reason", "bankid_session_id", "poll_lease_until")} == {
      "status": "declined", "decline_reason": "Fel belopp i avtalet", "bankid_session_id": None, "poll_lease_until": None,
    }  # fmt: skip
    assert row["declined_at"] == request["declined_at"]
    assert abs(row["declined_at"] - world.now) < timedelta(milliseconds=1)

  @pytest.mark.parametrize(("reason", "kept"), [("x" * 600, "x" * 500), ("   ", None), (None, None)])
  async def test_keeps_at_most_500_characters_of_the_reason_and_none_for_a_blank_one(self, world: World, reason: Any, kept: Any) -> None:
    await self.decline(world, reason=reason)
    assert (await world.row())["decline_reason"] == kept

  async def test_refuses_and_leaves_the_signer_pending_when_the_request_closed_in_the_meantime(self, world: World) -> None:
    scope = await world.scope(signer={"bankid_session_id": None})
    await world.sql("UPDATE signing_requests SET status = 'cancelled', cancelled_at = now() WHERE id = :r", r=world.request_id)
    assert await self.decline(world, scope) == CLOSED
    assert (await world.row())["status"] == "pending"
