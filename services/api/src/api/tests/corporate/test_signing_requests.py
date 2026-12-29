"""Ports of src/lib/signing/__tests__/requests.test.ts (42), check-signers.test.ts (2) and verify.test.ts (5), on real rows: who and what
can be sent for signing, what is stored (token hashes, never a clear token; a typed personnummer only hashed and encrypted, on the private
table), who is mailed and who gets the link in the answer, the sender's cancel and remind, and the public check of a signed file. The mail,
the base URL, the capability, the usage gate and BankID (the registry's tic services) are faked. More cases than Accounted's: the preview,
the views and the switch."""

import json
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.auth import bankid
from api.billing import service as billing
from api.bookkeeping.documents_bucket import LocalDocumentsBucket
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.companies import capabilities
from api.events.bus import event_bus
from api.mailer import brand_sender, send_signing_request
from api.settings import settings
from api.signing import bankid_provider, repository, requests, verify
from api.signing.document import sha256_hex
from api.signing.requests import CreateSigningRequestInput, SignerInput
from api.signing.switched_on import signing_switched_on
from api.signing.tokens import hash_signing_token
from api.tests.annual_report.versions import ReportVersions
from api.tests.corporate.conftest import done, preview, refused
from api.tests.corporate.signing_desk import Desk as BaseDesk
from api.tests.corporate.signing_desk import open_desk
from api.tests.corporate.signing_world import BANKID_TEST_KEY, BASE_URL, PN, one_page_pdf
from api.tests.fixtures.pg import insert_company, insert_user
from api.tests.reconciliation.conftest import Recorder
from api.tests.reconciliation.conftest import bucket as bucket
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# created_at is the database's own now, and a request expires after it.
NOW = datetime.now(UTC).replace(microsecond=0)
MS = NOW.timestamp() * 1000
UNAVAILABLE = refused("SIGNING_UNAVAILABLE")
CLOSED, NOT_FOUND = refused("SIGNING_REQUEST_CLOSED"), refused("SIGNING_REQUEST_NOT_FOUND")
FORBIDDEN = refused("FORBIDDEN", "Bara den som skickade signeringen, företagets ägare eller en administratör kan ändra den.")
OTHER = "00000000-0000-4000-8000-0000000000aa"


def js_iso(at: datetime, ms: str = "000") -> str:
  return at.strftime(f"%Y-%m-%dT%H:%M:%S.{ms}Z")


def signer(name: str = "Anna Andersson", **fields: Any) -> SignerInput:
  empty = {"email": None, "role_label": None, "user_id": None, "personal_number": None, "annual_report_signature_id": None}
  return cast(SignerInput, {"name": name, **empty, **fields})


ANNA = signer(email="anna@example.se")
ERIK = signer("Erik Eriksson", email="erik@example.se")


def invalid(reason: str) -> OperationOutcome:
  return refused("SIGNING_SIGNERS_INVALID", details={"reason": reason})


def token_of(url: str) -> str:
  return url.split("/signera/")[1]


class Desk(BaseDesk):
  mail: Recorder
  capability: Recorder
  usage: Recorder
  cancel: Recorder
  services: dict[str, Any]
  tic: Any

  def input(self, *signers: SignerInput, **fields: Any) -> CreateSigningRequestInput:
    base = {"document_id": str(self.document_id), "title": "Hyresavtal", "message": None, "expires_in_days": None, "send_email": None}
    rest = {"signers": list(signers) or [ANNA], "created_via": "app", "annual_report_version_id": None}
    return cast(CreateSigningRequestInput, {**base, **rest, **fields})

  async def create(self, *signers: SignerInput, **fields: Any) -> OperationOutcome:
    return await requests.create_signing_request(self.ctx(), self.input(*signers, **fields), now=MS)

  async def refuses(self, expected: OperationOutcome, *signers: SignerInput, **fields: Any) -> None:
    assert await self.create(*signers, **fields) == expected
    assert await self.rows("signing_requests") == []
    assert self.mail.calls == []

  async def signers(self) -> list[dict[str, Any]]:
    return await self.rows("signing_request_signers", "position")

  async def bankid_login(self, user_id: UUID) -> None:
    await self.sql(
      "INSERT INTO bankid_identities (user_id, personal_number_hash, personal_number_enc, given_name, surname) VALUES (:u, :h, :e, 'Erik', 'E')",
      u=user_id, h=bankid.hash_personal_number(PN), e=bankid.encrypt_personal_number(PN),
    )  # fmt: skip


@pytest_asyncio.fixture
async def desk(session: AsyncSession, bucket: LocalDocumentsBucket, monkeypatch: pytest.MonkeyPatch) -> Desk:
  desk = await open_desk(Desk(session, bucket))
  desk.mail, desk.capability, desk.usage, desk.cancel = Recorder(True), Recorder(True), Recorder(None), Recorder(None)
  desk.services = dict(zip(bankid_provider.SERVICE_KEYS, (Recorder(), Recorder(), desk.cancel), strict=True))
  desk.tic = SimpleNamespace(id="tic", services=desk.services)
  monkeypatch.setattr(settings, "SIGNING_ENABLED", "1")
  monkeypatch.setattr(settings, "SIGNING_ARSREDOVISNING_ENABLED", "1")
  monkeypatch.setattr(settings, "BANKID_ENCRYPTION_KEY", BANKID_TEST_KEY)
  monkeypatch.setattr(bankid, "is_bankid_enabled", lambda: True)
  monkeypatch.setattr(bankid_provider, "extension_registry", SimpleNamespace(get=lambda _key: desk.tic))
  monkeypatch.setattr(capabilities, "has_capability", desk.capability)
  monkeypatch.setattr(billing, "usage_gate_refusal", desk.usage)
  monkeypatch.setattr(brand_sender, "get_base_url_for_company", Recorder(BASE_URL))
  monkeypatch.setattr(send_signing_request, "send_signing_request_mail", desk.mail)
  return desk


async def test_availability_the_rollout_and_the_provider_offer_it_the_plan_and_the_arsredovisning_rollout_decide_the_rest(
  desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
  async def answer() -> tuple[bool, bool, bool]:
    state = await requests.signing_availability(desk.session, desk.company_id)
    return state["offered"], state["available"], state["arsredovisning"]

  assert await answer() == (True, True, True)
  monkeypatch.setattr(settings, "SIGNING_ARSREDOVISNING_ENABLED", "")
  assert await answer() == (True, True, False)
  desk.capability.result = False
  monkeypatch.setattr(settings, "SIGNING_ARSREDOVISNING_ENABLED", "1")
  assert await answer() == (True, False, False)
  monkeypatch.setattr(settings, "SIGNING_ENABLED", OTHER)
  assert await answer() == (False, False, False)


async def test_switched_on_is_the_rollout_and_the_bankid_flag(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
  assert signing_switched_on(str(desk.company_id))
  monkeypatch.setattr(settings, "SIGNING_ENABLED", OTHER)
  assert not signing_switched_on(str(desk.company_id))
  monkeypatch.setattr(settings, "SIGNING_ENABLED", "1")
  monkeypatch.setattr(bankid, "is_bankid_enabled", lambda: False)
  assert not signing_switched_on(str(desk.company_id))


class TestCreateRefuses:
  async def test_when_the_switch_or_bankid_is_off_or_no_provider_is_wired_before_reading_anything(self, desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SIGNING_ENABLED", "")
    await desk.refuses(UNAVAILABLE)
    monkeypatch.setattr(settings, "SIGNING_ENABLED", "1")
    monkeypatch.setattr(bankid, "is_bankid_enabled", lambda: False)
    await desk.refuses(UNAVAILABLE)
    monkeypatch.setattr(bankid, "is_bankid_enabled", lambda: True)
    desk.tic = None
    await desk.refuses(UNAVAILABLE)
    assert desk.capability.calls == desk.usage.calls == []

  async def test_when_the_rollout_leaves_the_company_out(self, desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SIGNING_ENABLED", OTHER)
    await desk.refuses(UNAVAILABLE)
    monkeypatch.setattr(settings, "SIGNING_ENABLED", f"{OTHER}, {str(desk.company_id).upper()}")
    desk.capability.result = False
    await desk.refuses(refused("SIGNING_CAPABILITY_BLOCKED"))

  async def test_when_the_plan_does_not_hold_signing_asking_for_this_company_only(self, desk: Desk) -> None:
    desk.capability.result = False
    await desk.refuses(refused("SIGNING_CAPABILITY_BLOCKED"))
    assert [args[1:] for args, _ in desk.capability.calls] == [(desk.company_id, "signing")]
    assert desk.usage.calls == []

  async def test_an_annual_report_request_while_that_rollout_leaves_the_company_out(self, desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SIGNING_ARSREDOVISNING_ENABLED", "")
    await desk.refuses(UNAVAILABLE, annual_report_version_id=str(uuid4()))

  async def test_a_blank_title(self, desk: Desk) -> None:
    await desk.refuses(refused("VALIDATION_ERROR", details={"field": "title"}), title="   ")

  async def test_a_document_that_is_not_a_current_pdf_of_at_most_10_mb_that_opens(self, desk: Desk) -> None:
    unsupported = refused("SIGNING_DOCUMENT_UNSUPPORTED")
    was = {"mime_type": "application/pdf", "is_current_version": True, "file_size_bytes": len(desk.pdf)}
    for change in ({"mime_type": "image/png"}, {"is_current_version": False}, {"file_size_bytes": 10 * 1024 * 1024 + 1}):
      await desk.update("document_attachments", desk.document_id, **{**was, **change})
      await desk.refuses(unsupported)
    not_pdf = b"just text, not a pdf"
    await desk.store(not_pdf)
    await desk.update("document_attachments", desk.document_id, **{**was, "sha256_hash": sha256_hex(not_pdf), "file_size_bytes": len(not_pdf)})
    await desk.refuses(unsupported)

  async def test_a_document_not_in_the_archive_or_in_storage_or_no_longer_matching_its_hash(self, desk: Desk) -> None:
    await desk.refuses(refused("SIGNING_DOCUMENT_NOT_FOUND"), document_id=str(uuid4()))
    await desk.bucket.remove([desk.path])
    await desk.refuses(refused("SIGNING_DOCUMENT_NOT_FOUND"))
    await desk.store(one_page_pdf("Ett annat avtal"))
    await desk.refuses(refused("SIGNING_DOCUMENT_CHANGED"))

  async def test_a_document_whose_stored_key_is_not_inside_the_company(self, desk: Desk) -> None:
    elsewhere = "documents/22222222-2222-4222-8222-222222222222/user-9/hyresavtal.pdf"
    await desk.bucket.upload(elsewhere, desk.pdf, "application/pdf")
    await desk.update("document_attachments", desk.document_id, storage_path=elsewhere)
    await desk.refuses(refused("SIGNING_DOCUMENT_NOT_FOUND"))

  async def test_no_signer_more_than_5_and_a_signer_without_a_name(self, desk: Desk) -> None:
    await desk.refuses(invalid("count"), signers=[])
    await desk.refuses(invalid("count"), *(signer(f"Person {i}") for i in range(6)))
    await desk.refuses(invalid("name"), signer("  "))

  async def test_an_arsredovisning_has_up_to_20_signer_slots(self, desk: Desk) -> None:
    async def check(count: int, twice: bool) -> OperationOutcome:
      people = [signer(f"Ledamot {i}") for i in range(count)]
      return await requests.check_signers(desk.session, desk.company_id, people, same_person_may_sign_twice=twice)

    assert await check(6, False) == invalid("count")
    assert (await check(20, True)).ok
    assert await check(21, True) == invalid("count")

  async def test_the_same_address_twice_whatever_its_case_and_spaces(self, desk: Desk) -> None:
    await desk.refuses(invalid("duplicate_email"), ANNA, signer("Anna B", email=" ANNA@Example.se "))

  async def test_a_user_who_is_not_a_member_and_the_same_member_twice(self, desk: Desk) -> None:
    await desk.refuses(invalid("not_a_member"), signer("Erik", user_id=str(await insert_user(desk.session))))
    member = str(await desk.member())
    await desk.refuses(invalid("duplicate_member"), signer("Erik", user_id=member), signer("Erik igen", user_id=member))

  async def test_an_invalid_personnummer_and_the_same_one_twice(self, desk: Desk) -> None:
    for number in ("199001011234", "19900101", "abc"):
      await desk.refuses(invalid("personnummer"), signer(personal_number=number))
    twice = signer(personal_number=PN), signer("Anna igen", personal_number="900101-1239")
    await desk.refuses(invalid("duplicate_personnummer"), *twice)

  async def test_an_annual_report_signer_without_a_slot_and_a_plain_signer_with_one(self, desk: Desk) -> None:
    slotted = signer(annual_report_signature_id=str(uuid4()))
    await desk.refuses(invalid("annual_report_slots"), slotted, signer("Erik"), annual_report_version_id=str(uuid4()))
    await desk.refuses(invalid("annual_report_slots"), slotted)


class TestCheckSigners:
  TWICE = (("Styrelseledamot", "anna@example.se"), ("VD", "anna@example.se"))

  async def check(self, desk: Desk, *, email: bool = True, twice: bool = False) -> OperationOutcome:
    member = str(await desk.member())
    people = [signer(role_label=role, email=address if email else None, user_id=member) for role, address in self.TWICE]
    return await requests.check_signers(desk.session, desk.company_id, people, same_person_may_sign_twice=twice)

  async def test_refuses_the_same_person_twice_on_an_ordinary_request(self, desk: Desk) -> None:
    assert await self.check(desk) == invalid("duplicate_email")
    assert await self.check(desk, email=False) == invalid("duplicate_member")

  async def test_lets_one_person_hold_two_arsredovisning_slots(self, desk: Desk) -> None:
    outcome = await self.check(desk, twice=True)
    assert [(s.position, s.role_label) for s in outcome.data] == [(1, "Styrelseledamot"), (2, "VD")]


class TestCreate:
  async def test_stores_the_request_over_the_hash_token_hashes_only_and_a_private_lock_for_a_typed_personnummer(self, desk: Desk) -> None:
    member = await desk.member()
    await desk.bankid_login(member)
    outcome = await desk.create(
      signer(" Anna Andersson ", email=" Anna@Example.se ", role_label=" VD ", personal_number="19900101-1239"),
      signer("Erik Eriksson", email="erik@example.se", user_id=str(member)),
      signer("Cecilia Carlsson"),
      title="  Hyresavtal 2026  ",
      message="  Hej, skriv under  ",
    )
    assert (outcome.ok, outcome.created) == (True, True)
    (request,) = await desk.rows("signing_requests")
    stored = {key: request[key] for key in ("created_by", "created_via", "document_id", "document_sha256", "title", "message", "expires_at", "status")}
    assert stored == {
      "created_by": desk.sender_id,
      "created_via": "app",
      "document_id": desk.document_id,
      "document_sha256": sha256_hex(desk.pdf),
      "title": "Hyresavtal 2026",
      "message": "Hej, skriv under",
      "expires_at": NOW + timedelta(days=14),
      "status": "open",
    }
    rows = await desk.signers()
    assert [(r["position"], r["name"], r["email"], r["role_label"], r["user_id"], r["lock_kind"]) for r in rows] == [
      (1, "Anna Andersson", "anna@example.se", "VD", None, "personnummer"),
      (2, "Erik Eriksson", "erik@example.se", None, member, "member"),
      (3, "Cecilia Carlsson", None, None, None, "none"),
    ]
    (lock,) = await desk.rows("signing_signer_private", "signer_id")
    assert (lock["signer_id"], lock["lock_personnummer_hash"]) == (rows[0]["id"], bankid.hash_personal_number(PN))
    assert bankid.decrypt_stored_personal_number(lock["lock_personnummer_encrypted"]) == PN
    # The clear number never reaches the rows; every clear token exists only in a URL (a mail, or the answer).
    everything = repr([request, rows, lock])
    assert PN not in everything and "19900101-1239" not in everything
    urls = [call["url"] for _, call in desk.mail.calls] + [s["url"] for s in outcome.data["signers"] if s["url"]]
    assert len({r["token_hash"] for r in rows}) == len(urls) == 3
    for url in urls:
      assert re.fullmatch(rf"{re.escape(BASE_URL)}/signera/[A-Za-z0-9_-]{{43}}", url)
      assert hash_signing_token(token_of(url)) in {r["token_hash"] for r in rows}
      assert token_of(url) not in everything
    assert {**outcome.data, "signers": None} == {
      "signing_request_id": str(request["id"]),
      "status": "open",
      "title": "Hyresavtal 2026",
      "document_id": str(desk.document_id),
      "document_sha256": sha256_hex(desk.pdf),
      "expires_at": js_iso(NOW + timedelta(days=14)),
      "signers": None,
    }

  async def test_mails_the_signers_with_an_address_and_answers_the_url_only_for_the_others(self, desk: Desk) -> None:
    outcome = await desk.create(ANNA, signer("Cecilia"), ERIK, message="Hej")
    rows = await desk.signers()
    assert [call["email"] for _, call in desk.mail.calls] == ["anna@example.se", "erik@example.se"]
    for (_, call), row in zip(desk.mail.calls, (rows[0], rows[2]), strict=True):
      assert hash_signing_token(token_of(call["url"])) == row["token_hash"]
      expected = {
        "company_id": desk.company_id,
        "company_name": "Bolaget AB",
        "requester": "Karin Byråsson",
        "title": "Hyresavtal",
        "expires_at": js_iso(NOW + timedelta(days=14)),
        "message": "Hej",
        "page_count": 1,
        "signer_count": 3,
      }
      assert expected.items() <= call.items()
    answered = outcome.data["signers"]
    assert [(s["signer_id"], s["email_sent"], s["url"] is None) for s in answered] == [
      (str(rows[0]["id"]), True, True),
      (str(rows[1]["id"]), False, False),
      (str(rows[2]["id"]), True, True),
    ]
    assert hash_signing_token(token_of(answered[1]["url"])) == rows[1]["token_hash"]
    assert [r["link_sent_at"] for r in rows] == [NOW, None, NOW]

  async def test_answers_every_url_and_mails_nobody_when_told_not_to_send(self, desk: Desk) -> None:
    outcome = await desk.create(ANNA, ERIK, send_email=False)
    assert desk.mail.calls == []
    assert all(s["url"] and not s["email_sent"] for s in outcome.data["signers"])
    assert [r["link_sent_at"] for r in await desk.signers()] == [None, None]

  async def test_answers_the_url_when_the_mail_did_not_go_out(self, desk: Desk) -> None:
    desk.mail.result = False
    outcome = await desk.create()
    (answered,) = outcome.data["signers"]
    assert not answered["email_sent"] and "/signera/" in answered["url"]
    assert [r["link_sent_at"] for r in await desk.signers()] == [None]

  async def test_locks_a_member_only_when_they_have_a_bankid_login(self, desk: Desk) -> None:
    member = await desk.member()
    assert (await desk.create(signer("Erik", user_id=str(member)))).ok
    assert [(r["user_id"], r["lock_kind"]) for r in await desk.signers()] == [(member, "none")]
    assert await desk.rows("signing_signer_private", "signer_id") == []

  async def test_keeps_the_expiry_between_one_and_90_days(self, desk: Desk) -> None:
    for asked, days in ((365, 90), (0, 1), (30.7, 30)):
      outcome = await desk.create(expires_in_days=asked)
      assert outcome.data["expires_at"] == js_iso(NOW + timedelta(days=days))

  async def test_cuts_the_expiry_to_whole_milliseconds(self, desk: Desk) -> None:
    outcome = await requests.create_signing_request(desk.ctx(), desk.input(ANNA), now=MS + 142.75)
    expires = NOW + timedelta(days=14)
    assert outcome.data["expires_at"] == js_iso(expires, "142")
    assert [call["expires_at"] for _, call in desk.mail.calls] == [js_iso(expires, "142")]
    assert [r["expires_at"] for r in await desk.rows("signing_requests")] == [expires + timedelta(milliseconds=142)]

  async def test_stops_at_the_signings_the_month_includes(self, desk: Desk) -> None:
    details = {"kind": "signing", "included": 3, "unit_price_ore": 1000}
    desk.usage.result = {"code": "USAGE_LIMIT_REACHED", "details": details, "messageSv": "x"}
    await desk.refuses(refused("USAGE_LIMIT_REACHED", "x", details))
    assert [args[1:] for args, _ in desk.usage.calls] == [(desk.company_id, "signing")]

  async def test_carries_the_slots_of_an_annual_report_request_which_the_month_always_includes(self, desk: Desk) -> None:
    desk.usage.result = {"code": "USAGE_LIMIT_REACHED"}
    versions = ReportVersions(desk.session, desk.seeded)
    version = await versions.add()
    slots = [await versions.slot(version), await versions.slot(version, "VD", "Erik Eriksson")]
    people = [signer("Anna Andersson", annual_report_signature_id=str(slots[0])), signer("Erik Eriksson", annual_report_signature_id=str(slots[1]))]
    assert (await desk.create(*people, annual_report_version_id=str(version))).ok
    assert desk.usage.calls == []
    assert [r["annual_report_version_id"] for r in await desk.rows("signing_requests")] == [version]
    assert [r["annual_report_signature_id"] for r in await desk.signers()] == slots

  @pytest.mark.parametrize("failing", ["insert_signer", "insert_personnummer_lock"])
  async def test_takes_the_request_away_again_when_a_signer_or_the_lock_is_not_stored(self, desk: Desk, failing: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(session: AsyncSession, *_: Any) -> None:
      await session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(repository, failing, broken)
    outcome = await desk.create(signer(email="anna@example.se", personal_number=PN))
    assert (outcome.ok, outcome.code, str(outcome.error)) == (False, "INTERNAL_ERROR", "division by zero")
    assert await desk.rows("signing_requests") == []
    assert desk.mail.calls == []

  async def test_says_it_was_requested(self, desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    emit = Recorder()
    monkeypatch.setattr(event_bus, "emit", emit)
    outcome = await desk.create(ANNA, ERIK)
    ((emitted,), _) = emit.calls[0]
    assert (emitted.type, emitted.payload.signing_request_id, emitted.payload.signer_count) == (
      "signing.requested",
      outcome.data["signing_request_id"],
      2,
    )


async def test_a_preview_applies_every_rule_and_stores_mints_and_mails_nothing(desk: Desk) -> None:
  await desk.bucket.remove([desk.path])
  input_ = desk.input(ANNA, signer("Cecilia"), title=" Hyresavtal ", expires_in_days=30)
  person = {"role_label": None, "lock": "none"}
  assert await requests.preview_signing_request(desk.ctx(), input_) == preview(
    {
      "document_id": str(desk.document_id),
      "file_name": "hyresavtal.pdf",
      "document_sha256": sha256_hex(desk.pdf),
      "title": "Hyresavtal",
      "message": None,
      "valid_days": 30,
      "signers": [
        {"position": 1, "name": "Anna Andersson", "email": "anna@example.se", **person, "email_will_be_sent": True},
        {"position": 2, "name": "Cecilia", "email": None, **person, "email_will_be_sent": False},
      ],
      "urls": None,
    }
  )
  assert await requests.preview_signing_request(desk.ctx(), desk.input(signer(" "))) == invalid("name")
  assert await desk.rows("signing_requests") == desk.mail.calls == desk.usage.calls == []


class TestDescribeRequester:
  async def describe(self, desk: Desk) -> tuple[str, str]:
    return tuple(await requests.describe_requester(desk.session, str(desk.company_id), str(desk.sender_id)))

  async def team(self, desk: Desk, name: str, kind: str) -> None:
    team_id = uuid4()
    await desk.sql("INSERT INTO teams (id, name, kind, created_by) VALUES (:id, :n, :k, :u)", id=team_id, n=name, k=kind, u=desk.sender_id)
    await desk.sql("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'owner') ON CONFLICT DO NOTHING", t=team_id, u=desk.sender_id)
    await desk.update("companies", desk.company_id, team_id=team_id)

  async def test_names_the_byra_team_the_sender_acts_through(self, desk: Desk) -> None:
    await self.team(desk, " Byrån AB ", "byra")
    assert await self.describe(desk) == ("Bolaget AB", "Byrån AB")

  async def test_names_the_sender_not_their_personal_team(self, desk: Desk) -> None:
    await self.team(desk, "Personal", "personal")
    assert await self.describe(desk) == ("Bolaget AB", "Karin Byråsson")

  async def test_names_the_sender_else_the_company_else_says_foretaget(self, desk: Desk) -> None:
    assert await self.describe(desk) == ("Bolaget AB", "Karin Byråsson")
    await desk.sql("UPDATE profiles SET full_name = '  ' WHERE id = :u", u=desk.sender_id)
    assert await self.describe(desk) == ("Bolaget AB", "Bolaget AB")
    assert await requests.describe_requester(desk.session, str(uuid4()), str(desk.sender_id)) == ("Företaget", "Företaget")


class TestViews:
  async def test_lists_the_companys_requests_newest_first_with_their_signers(self, desk: Desk) -> None:
    ctx = desk.ctx()
    assert await requests.list_signing_requests(ctx) == []
    old = await desk.request(created_at=NOW - timedelta(days=20), expires_at=NOW - timedelta(days=6))
    await desk.signer(2, "Erik Eriksson")
    anna = await desk.signed(1, "Anna", "Anna", "Andersson", NOW - timedelta(days=19), email="anna@example.se", role_label="VD")
    new = await desk.request(created_at=NOW, expires_at=NOW + timedelta(days=14))
    first, second = await requests.list_signing_requests(ctx, now=MS)
    assert [(r["signing_request_id"], r["state"]) for r in (first, second)] == [(str(new), "open"), (str(old), "expired")]
    assert first["signers"] == []
    assert [(s["name"], s["status"], s["bankid_name"]) for s in second["signers"]] == [
      ("Anna", "signed", "Anna Andersson"),
      ("Erik Eriksson", "pending", None),
    ]
    assert (second["signers"][0]["signer_id"], second["signers"][0]["lock"]) == (str(anna), "none")
    assert await requests.get_signing_request(ctx, str(old), now=MS) == done(second)
    assert len(await requests.list_signing_requests(ctx, limit=1)) == 1

  async def test_filters_by_the_document_in_any_part_the_version_and_the_status(self, desk: Desk) -> None:
    signed, evidence, version = uuid4(), uuid4(), uuid4()
    times = {"created_at": NOW, "expires_at": NOW + timedelta(days=14)}
    sealed = await desk.request(**times, status="completed", completed_at=NOW, signed_document_id=signed, evidence_document_id=evidence)
    board = await desk.request(**times, document_id=uuid4(), annual_report_version_id=version)

    async def found(**filters: Any) -> set[str]:
      return {r["signing_request_id"] for r in await requests.list_signing_requests(desk.ctx(), **filters)}

    for document_id in (desk.document_id, signed, evidence):
      assert await found(document_id=str(document_id)) == {str(sealed)}
    assert await found(annual_report_version_id=str(version)) == await found(status="open") == {str(board)}
    assert await found(status="declined") == set()

  async def test_never_answers_another_companys_request(self, desk: Desk) -> None:
    request_id = await desk.request(expires_at=NOW)
    other = await insert_company(desk.session, desk.sender_id)
    ctx = requests.OperationContext(session=desk.session, company_id=other, user_id=desk.sender_id, log=desk.log)
    assert await requests.list_signing_requests(ctx) == []
    assert await requests.get_signing_request(ctx, str(request_id)) == NOT_FOUND
    assert await requests.cancel_signing_request(ctx, str(request_id)) == NOT_FOUND
    assert await requests.remind_signer(ctx, str(request_id), str(uuid4())) == NOT_FOUND


class TestCancel:
  @pytest_asyncio.fixture(autouse=True)
  async def request_(self, desk: Desk) -> None:
    await desk.request(created_at=NOW - timedelta(hours=1), expires_at=NOW + timedelta(days=14))
    await desk.signer(bankid_session_id="sess-1", bankid_session_started_at=NOW, poll_lease_until=NOW)

  async def cancel(self, desk: Desk, user_id: UUID | None = None, **options: Any) -> OperationOutcome:
    return await requests.cancel_signing_request(desk.ctx(user_id), str(desk.request_id), now=MS, **options)

  def cancelled(self, desk: Desk) -> OperationOutcome:
    return done({"signing_request_id": str(desk.request_id), "cancelled": True})

  async def test_answers_not_found_for_an_unknown_request(self, desk: Desk) -> None:
    assert await requests.cancel_signing_request(desk.ctx(), str(uuid4())) == NOT_FOUND

  @pytest.mark.parametrize(("role", "may"), [("member", False), ("viewer", False), ("owner", True), ("admin", True)])
  async def test_lets_only_the_sender_an_owner_or_an_admin_cancel(self, desk: Desk, role: str, may: bool) -> None:
    assert await self.cancel(desk, await desk.member(role)) == (self.cancelled(desk) if may else FORBIDDEN)
    assert [r["status"] for r in await desk.rows("signing_requests")] == ["cancelled" if may else "open"]

  async def test_lets_the_sender_cancel_whatever_their_role(self, desk: Desk) -> None:
    await desk.sql("DELETE FROM company_members WHERE user_id = :u", u=desk.sender_id)
    assert await self.cancel(desk) == self.cancelled(desk)

  async def test_answers_the_same_for_a_request_already_cancelled_without_writing(self, desk: Desk) -> None:
    before = NOW - timedelta(minutes=30)
    await desk.update("signing_requests", desk.request_id, status="cancelled", cancelled_at=before)
    assert await self.cancel(desk) == self.cancelled(desk)
    assert [r["cancelled_at"] for r in await desk.rows("signing_requests")] == [before]
    assert desk.cancel.calls == []

  async def test_refuses_a_closed_request_and_one_another_call_closed_first(self, desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    for status, at in (("completed", "completed_at"), ("declined", "declined_at")):
      request_id = await desk.request(expires_at=NOW, status=status, **{at: NOW})
      assert await requests.cancel_signing_request(desk.ctx(), str(request_id)) == CLOSED
      # Read as open, closed by the time it is written.
      stale = await repository.company_request(desk.session, desk.company_id, str(request_id))
      assert stale is not None
      with monkeypatch.context() as patch:
        patch.setattr(repository, "company_request", Recorder({**stale, "status": "open"}))
        assert await requests.cancel_signing_request(desk.ctx(), str(request_id)) == CLOSED
    assert desk.cancel.calls == []

  async def test_closes_an_open_request_and_stops_the_bankid_signings_in_progress(self, desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    emit = Recorder()
    monkeypatch.setattr(event_bus, "emit", emit)
    desk.cancel.result = RuntimeError("TIC down")
    assert await self.cancel(desk) == self.cancelled(desk)
    assert [(r["status"], r["cancelled_at"]) for r in await desk.rows("signing_requests")] == [("cancelled", NOW)]
    assert [args for args, _ in desk.cancel.calls] == [("sess-1",)]
    assert [(r["status"], r["bankid_session_id"], r["poll_lease_until"]) for r in await desk.signers()] == [("pending", None, None)]
    assert [args[0].type for args, _ in emit.calls] == ["signing.cancelled"]

  async def test_a_dry_run_writes_nothing(self, desk: Desk) -> None:
    outcome = await self.cancel(desk, dry_run=True)
    assert outcome == preview({"signing_request_id": str(desk.request_id), "title": "Hyresavtal", "will_cancel": True})
    assert [r["status"] for r in await desk.rows("signing_requests")] == ["open"]


class TestRemind:
  @pytest_asyncio.fixture(autouse=True)
  async def request_(self, desk: Desk) -> None:
    await desk.request(created_at=NOW - timedelta(days=5), expires_at=NOW + timedelta(days=9), message="Hej")
    self.signer_id = await desk.signer(email="anna@example.se", link_sent_at=NOW - timedelta(days=2))

  async def remind(self, desk: Desk, user_id: UUID | None = None, **options: Any) -> OperationOutcome:
    return await requests.remind_signer(desk.ctx(user_id), str(desk.request_id), str(self.signer_id), now=MS, **options)

  async def reminded(self, desk: Desk) -> bool:
    return (await desk.signers())[0]["last_reminded_at"] == NOW

  async def test_lets_only_the_sender_an_owner_or_an_admin_remind(self, desk: Desk) -> None:
    assert await self.remind(desk, await desk.member("member")) == FORBIDDEN
    assert (await self.remind(desk, await desk.member("admin"))).ok

  async def test_refuses_a_request_not_open_an_unknown_signer_and_one_who_signed_or_declined(self, desk: Desk) -> None:
    assert await requests.remind_signer(desk.ctx(), str(uuid4()), str(self.signer_id)) == NOT_FOUND
    assert await requests.remind_signer(desk.ctx(), str(desk.request_id), str(uuid4()), now=MS) == refused("SIGNING_SIGNER_NOT_FOUND")
    for closed in ({"expires_at": NOW - timedelta(milliseconds=1)}, {"status": "cancelled", "cancelled_at": NOW}):
      await desk.update("signing_requests", desk.request_id, **closed)
      assert await self.remind(desk) == CLOSED
      await desk.update("signing_requests", desk.request_id, expires_at=NOW + timedelta(days=9), status="open", cancelled_at=None)
    names = {"bankid_given_name": "Anna", "bankid_surname": "Andersson", "user_visible_data": "text"}
    for state in ({"status": "declined", "declined_at": NOW}, {"status": "signed", "signed_at": NOW, "declined_at": None, **names}):
      await desk.update("signing_request_signers", self.signer_id, **state)
      assert await self.remind(desk) == refused("SIGNING_SIGNER_NOT_PENDING")
    assert not await self.reminded(desk)
    assert desk.mail.calls == []

  async def test_gives_a_signer_without_an_address_a_new_link_ignoring_the_mail_interval(self, desk: Desk) -> None:
    last = NOW - timedelta(hours=1)
    await desk.update("signing_request_signers", self.signer_id, email=None, link_sent_at=None, last_reminded_at=last)
    outcome = await self.remind(desk)
    assert not outcome.data["email_sent"]
    assert re.search(r"/signera/[A-Za-z0-9_-]{43}$", outcome.data["url"])
    assert await self.reminded(desk) and desk.mail.calls == []

  @pytest.mark.parametrize(
    ("link_hours", "reminder_hours", "may"), [(23, None, False), (72, 1, False), (72, 25, True), (None, None, True)]
  )  # fmt: skip
  async def test_reminds_at_most_once_per_24_hours_after_the_last_mail(self, desk: Desk, link_hours: int | None, reminder_hours: int | None, may: bool) -> None:
    def ago(hours: int | None) -> datetime | None:
      return None if hours is None else NOW - timedelta(hours=hours)

    await desk.update("signing_request_signers", self.signer_id, link_sent_at=ago(link_hours), last_reminded_at=ago(reminder_hours))
    outcome = await self.remind(desk)
    assert outcome.ok if may else outcome == refused("SIGNING_REMIND_TOO_SOON")
    assert await self.reminded(desk) is may

  async def test_refuses_while_the_signer_may_be_in_a_bankid_signing_right_now(self, desk: Desk) -> None:
    session = {"bankid_session_id": "sess-1", "bankid_session_started_at": NOW - timedelta(minutes=2)}
    await desk.update("signing_request_signers", self.signer_id, link_sent_at=None, **session)
    assert await self.remind(desk) == refused("SIGNING_SESSION_ACTIVE")
    assert not await self.reminded(desk)
    await desk.update("signing_request_signers", self.signer_id, bankid_session_started_at=NOW - timedelta(minutes=10))
    assert (await self.remind(desk)).ok

  async def test_rotates_the_link_drops_the_session_and_mails_the_new_one(self, desk: Desk) -> None:
    session = {"bankid_session_id": "sess-1", "bankid_session_started_at": NOW - timedelta(minutes=10), "poll_lease_until": NOW}
    await desk.update("signing_request_signers", self.signer_id, **session)
    await desk.signer(2, "Erik Eriksson")
    (before, _) = await desk.signers()
    ids = {"signing_request_id": str(desk.request_id), "signer_id": str(self.signer_id)}
    assert await self.remind(desk) == done({**ids, "email_sent": True, "url": None})
    (after, _) = await desk.signers()
    assert after["token_hash"] != before["token_hash"]
    assert (after["last_reminded_at"], after["bankid_session_id"], after["poll_lease_until"]) == (NOW, None, None)
    ((_, sent),) = desk.mail.calls
    expected = {"email": "anna@example.se", "reminder": True, "title": "Hyresavtal", "message": "Hej", "requester": "Karin Byråsson", "signer_count": 2}
    assert expected.items() <= sent.items()
    assert datetime.fromisoformat(sent["expires_at"]) == NOW + timedelta(days=9)
    assert hash_signing_token(token_of(sent["url"])) == after["token_hash"]
    assert token_of(sent["url"]) not in repr(after)

  async def test_answers_the_new_link_when_the_mail_did_not_go_out(self, desk: Desk) -> None:
    desk.mail.result = False
    outcome = await self.remind(desk)
    assert not outcome.data["email_sent"]
    assert hash_signing_token(token_of(outcome.data["url"])) == (await desk.signers())[0]["token_hash"]

  async def test_mails_nothing_when_the_signer_stopped_being_pending_before_the_rotation(self, desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    stale = await repository.request_signers(desk.session, desk.company_id, [str(desk.request_id)])
    await desk.update("signing_request_signers", self.signer_id, status="declined", declined_at=NOW)
    monkeypatch.setattr(repository, "request_signers", Recorder(stale))
    assert await self.remind(desk) == refused("SIGNING_SIGNER_NOT_PENDING")
    assert desk.mail.calls == []

  async def test_a_dry_run_mints_nothing(self, desk: Desk) -> None:
    before = await desk.signers()
    outcome = await self.remind(desk, dry_run=True)
    ids = {"signing_request_id": str(desk.request_id), "signer_id": str(self.signer_id)}
    assert outcome == preview({**ids, "signer_name": "Anna Andersson", "email": "anna@example.se", "url": None})
    assert await desk.signers() == before


class TestVerifySignedFile:
  @pytest_asyncio.fixture(autouse=True)
  async def sealed(self, desk: Desk) -> None:
    """The request's signed copy is a document the system archived."""
    self.copy_id, self.copy_sha = uuid4(), "ab" * 32
    await desk.sql(
      """INSERT INTO document_attachments (id, user_id, company_id, storage_path, file_name, mime_type, sha256_hash, upload_source)
      VALUES (:id, :u, :c, :p, 'signerad.pdf', 'application/pdf', :sha, 'system')""",
      id=self.copy_id, u=desk.sender_id, c=desk.company_id, p=f"documents/{desk.company_id}/{self.copy_id}.pdf", sha=self.copy_sha,
    )  # fmt: skip
    done_at = {"status": "completed", "completed_at": NOW, "signed_document_id": self.copy_id, "evidence_document_id": uuid4()}
    await desk.request(title="Hyresavtal 2026", expires_at=NOW + timedelta(days=9), **done_at)
    await desk.signed(1, "A", "Anna", "Andersson", NOW - timedelta(minutes=30), email="anna@example.se", role_label="VD", mask="19900101-XXXX")
    await desk.signed(2, "E", "Erik", "Eriksson", NOW)

  async def test_answers_none_for_anything_that_is_not_a_sha_256_without_reading_anything(self, desk: Desk) -> None:
    assert verify.is_sha256_hex(self.copy_sha) and not verify.is_sha256_hex("xyz")
    nothing = cast(AsyncSession, None)
    assert await verify.verify_signed_file(nothing, "not-a-hash") is None
    assert await verify.verify_signed_file(nothing, self.copy_sha[1:]) is None

  async def test_finds_a_signed_copy_by_its_archived_hash_only_among_the_systems_documents(self, desk: Desk) -> None:
    found = await verify.verify_signed_file(desk.session, f" {self.copy_sha.upper()} ")
    assert found == {
      "match": "signed_copy",
      "title": "Hyresavtal 2026",
      "company_name": "Bolaget AB",
      "completed_at": NOW.isoformat(),
      "signers": [
        {"name": "Anna Andersson", "role_label": "VD", "signed_at": (NOW - timedelta(minutes=30)).isoformat()},
        {"name": "Erik Eriksson", "role_label": None, "signed_at": NOW.isoformat()},
      ],
    }
    await desk.update("document_attachments", self.copy_id, upload_source="file_upload")
    assert await verify.verify_signed_file(desk.session, self.copy_sha) is None

  async def test_never_answers_a_personnummer_an_email_or_an_id(self, desk: Desk) -> None:
    found = json.dumps(await verify.verify_signed_file(desk.session, self.copy_sha))
    for secret in (str(desk.request_id), str(desk.company_id), "@", "personnummer", "XXXX"):
      assert secret not in found

  async def test_falls_back_to_the_original_the_signatures_carry(self, desk: Desk) -> None:
    found = await verify.verify_signed_file(desk.session, sha256_hex(desk.pdf))
    assert found is not None
    assert (found["match"], found["title"]) == ("original", "Hyresavtal 2026")
    open_states = {"completed_at": None, "signed_document_id": None, "evidence_document_id": None}
    await desk.update("signing_requests", desk.request_id, status="cancelled", cancelled_at=NOW, **open_states)
    assert await verify.verify_signed_file(desk.session, sha256_hex(desk.pdf)) is None

  async def test_answers_none_when_nothing_completed_matches_or_the_company_is_gone(self, desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    assert await verify.verify_signed_file(desk.session, "cd" * 32) is None
    monkeypatch.setattr(repository, "company_name_and_team", Recorder(None))
    assert await verify.verify_signed_file(desk.session, self.copy_sha) is None
