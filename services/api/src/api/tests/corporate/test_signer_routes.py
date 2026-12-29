"""Ports of src/app/api/signera/__tests__/routes.test.ts (15), signing/__tests__/member-routes.test.ts (5),
verifiera/__tests__/route.test.ts (5), and src/lib/signing/__tests__/tokens.test.ts (8) and brand.test.ts (3): the signer's two
doors, the mailed link and the member's login. The BankID half of the ceremony is replaced as the TS replaced it; finding the
signer, the page's description and the document run on real rows."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping.documents_bucket import LocalDocumentsBucket
from api.common.token_rate_limit import create_token_rate_limiter
from api.companies import branding
from api.mailer.signing_mail_sender import resolve_signing_mail_identity
from api.models.user import User
from api.signing import ceremony, route, tokens, verify
from api.signing import endpoints as signing_endpoints
from api.signing.brand import SigningSenderBrand, signing_sender_brand
from api.signing.signature_record import SignatureEvidence, record_signing_signature
from api.tests.bookkeeping.conftest import anonymous, error_code
from api.tests.corporate.conftest import done, refused
from api.tests.fixtures.pg import insert_user
from api.tests.reconciliation.conftest import bucket as bucket
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

PDF = b"%PDF"
SHA = "ab" * 32
EVIDENCE: SignatureEvidence = {
  "given_name": "Erik",
  "surname": "Eriksson",
  "personnummer_hash": "0" * 64,
  "personnummer_masked": "19900101-XXXX",
  "completed_at": "2026-10-25T10:00:00Z",
  "user_visible_data": "Jag signerar *Hyresavtal* för Bolaget AB.",
  "signature_xml": "xml",
  "ocsp_response": "ocsp",
}


class Signing:
  """One open request of a company the test user does not belong to: Anna pending (the link's signer)."""

  def __init__(self, app: FastAPI, session: AsyncSession) -> None:
    self.app, self.session = app, session
    self.token = tokens.generate_signing_token().token
    self.request_id, self.signer_id, self.document_id = uuid4(), uuid4(), uuid4()
    self.company_id = self.sender_id = UUID(int=0)

  async def request(self, request_id: UUID, *, sent: datetime | None = None, expires: datetime) -> None:
    await self.sql(
      """INSERT INTO signing_requests (id, company_id, created_by, created_via, document_id, document_sha256, title, message, created_at, expires_at)
         VALUES (:id, :c, :u, 'app', :d, :sha, 'Hyresavtal', 'Hej, skriv under', :sent, :e)""",
      id=request_id, c=self.company_id, u=self.sender_id, d=self.document_id, sha=SHA, sent=sent or datetime.now(UTC), e=expires,
    )  # fmt: skip

  async def sql(self, statement: str, **params: Any) -> None:
    await self.session.execute(text(statement), params)

  async def document(self, document_id: UUID, bucket: LocalDocumentsBucket | None, *, key: str | None = None, name: str = "hyresavtal.pdf") -> None:
    path = key or f"documents/{self.company_id}/{document_id}.pdf"
    await self.sql(
      """INSERT INTO document_attachments (id, user_id, company_id, storage_path, file_name, file_size_bytes, mime_type, sha256_hash)
         VALUES (:id, :u, :c, :path, :name, 4, 'application/pdf', :sha)""",
      id=document_id, u=self.sender_id, c=self.company_id, path=path, name=name, sha=uuid4().hex * 2,
    )  # fmt: skip
    if bucket is not None:
      await bucket.upload(path, PDF, content_type="application/pdf")

  async def signer(self, position: int, name: str, **columns: Any) -> UUID:
    row = {
      "id": uuid4(),
      "company_id": self.company_id,
      "signing_request_id": self.request_id,
      "position": position,
      "name": name,
      "token_hash": tokens.generate_signing_token().hash,
      **columns,
    }
    await self.sql(f"INSERT INTO signing_request_signers ({', '.join(row)}) VALUES ({', '.join(f':{c}' for c in row)})", **row)
    signer_id: UUID = row["id"]
    return signer_id

  async def call(self, method: str = "GET", path: str = "", *, token: str | None = None, **kwargs: Any) -> httpx.Response:
    return await anonymous(self.app, method, f"/signera/{token or self.token}{path}", **kwargs)

  async def seal(self, signed: UUID | None, evidence: UUID | None) -> None:
    await self.sql(
      "UPDATE signing_requests SET status = 'completed', completed_at = now(), signed_document_id = :s, evidence_document_id = :e WHERE id = :r",
      s=signed, e=evidence, r=self.request_id,
    )  # fmt: skip


@pytest_asyncio.fixture
async def signing(app: FastAPI, client: httpx.AsyncClient, session: AsyncSession, bucket: LocalDocumentsBucket, monkeypatch: pytest.MonkeyPatch) -> Signing:
  branding.clear_brand_cache()
  monkeypatch.setattr(route, "general_limiter", create_token_rate_limiter(max=60, window_ms=600_000))
  world = Signing(app, session)
  world.sender_id = await insert_user(session)
  world.company_id = await make_company(session, world.sender_id, name="Bolaget AB")
  await world.sql("INSERT INTO profiles (id, email, full_name) VALUES (:u, 'karin@example.se', 'Karin Byråsson')", u=world.sender_id)
  await world.sql("DELETE FROM company_settings WHERE company_id = :c", c=world.company_id)
  await world.sql("INSERT INTO company_settings (company_id, logo_url) VALUES (:c, 'https://cdn.example.test/bolaget.png')", c=world.company_id)
  await world.document(world.document_id, bucket)
  await world.request(world.request_id, expires=datetime.now(UTC) + timedelta(days=14))
  anna = {"email": "anna@example.se", "role_label": "VD", "lock_kind": "personnummer", "token_hash": tokens.hash_signing_token(world.token)}
  await world.signer(1, "Anna Andersson", id=world.signer_id, **anna)
  return world


class Ceremony:
  def __init__(self) -> None:
    started = {"auto_start_token": "auto", "qr_start_token": "qr", "qr_start_secret": "secret", "expires_at": "2026-10-25T10:03:00.000Z"}
    self.answers: dict[str, Any] = {
      "start_signature": done(started),
      "poll_signature": done({"state": "pending", "hint_code": None, "qr_start_token": "qr", "qr_start_secret": "secret"}),
      "cancel_signature_session": done({"cancelled": True}),
      "decline_signature": done({"declined": True}),
    }
    self.calls: list[tuple[str, ceremony.SignerScope, dict[str, Any]]] = []

  def fake(self, name: str) -> Any:
    async def call(scope: ceremony.SignerScope, **kwargs: Any) -> Any:
      self.calls.append((name, scope, kwargs))
      return self.answers[name]

    return call


async def statement_timeout(scope: ceremony.SignerScope, **_: Any) -> Any:
  """A ceremony call whose statement PostgreSQL cancels, which aborts the transaction."""
  await scope.session.execute(text("DO $$ BEGIN RAISE EXCEPTION 'canceling statement due to statement timeout' USING ERRCODE = '57014'; END $$"))


@pytest.fixture(autouse=True)
def bankid(monkeypatch: pytest.MonkeyPatch) -> Ceremony:
  fake = Ceremony()
  for name in fake.answers:
    monkeypatch.setattr(ceremony, name, fake.fake(name))
  return fake


@pytest.mark.asyncio
class TestNotALiveLink:
  async def test_answers_404_for_a_malformed_token_without_reading_the_database(
    self, signing: Signing, bankid: Ceremony, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(ceremony.repository, "signer_by_token_hash", None)
    for method, path in (("GET", ""), ("POST", "/start")):
      res = await signing.call(method, path, token="short")
      assert (res.status_code, error_code(res)) == (404, "NOT_FOUND")
    assert bankid.calls == []

  async def test_answers_404_for_an_unknown_token_looked_up_by_its_hash(self, signing: Signing, bankid: Ceremony) -> None:
    res = await signing.call("POST", "/start", token=tokens.generate_signing_token().token)
    assert (res.status_code, error_code(res), bankid.calls) == (404, "NOT_FOUND", [])
    stored = (await signing.session.execute(text("SELECT to_jsonb(s)::text FROM signing_request_signers s"))).scalar_one()
    assert signing.token not in stored and tokens.hash_signing_token(signing.token) in stored

  async def test_answers_404_for_a_link_of_an_archived_company(self, signing: Signing) -> None:
    assert (await signing.call()).status_code == 200
    await signing.sql("UPDATE companies SET archived_at = now() WHERE id = :c", c=signing.company_id)
    assert (await signing.call()).status_code == 404

  async def test_answers_429_past_60_requests_per_token_and_the_poll_has_its_own_budget(self, signing: Signing) -> None:
    for _ in range(60):
      assert route.general_limiter.allow(f"token:{signing.token}")
    res = await signing.call()
    assert (res.status_code, error_code(res)) == (429, "RATE_LIMITED")
    assert (await signing.call("POST", "/poll")).status_code == 200


@pytest.mark.asyncio
class TestDescribe:
  async def test_shows_the_signers_page_without_an_address_or_a_personnummer(self, signing: Signing) -> None:
    erik = await signing.signer(2, "Erik Eriksson", bankid_session_id="sess-erik")
    signed = await record_signing_signature(signing.session, erik, "sess-erik", EVIDENCE)
    assert not isinstance(signed, str)
    res = await signing.call()
    assert (res.status_code, res.headers["cache-control"]) == (200, "private, no-store")
    data = res.json()["data"]
    sent_at, expires_at = data["request"].pop("sent_at"), data["request"].pop("expires_at")
    assert datetime.fromisoformat(sent_at) < datetime.fromisoformat(expires_at)
    assert data == {
      "request": {
        "title": "Hyresavtal",
        "message": "Hej, skriv under",
        "company_name": "Bolaget AB",
        "logo_url": "https://cdn.example.test/bolaget.png",
        "platform_name": "Fortknox",
        "requester": "Karin Byråsson",
        "file_name": "hyresavtal.pdf",
        "sha256": SHA,
        "state": "open",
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
        {"position": 1, "name": "Anna Andersson", "role_label": "VD", "status": "pending", "signed_at": None},
        {"position": 2, "name": "Erik Eriksson", "role_label": None, "status": "signed", "signed_at": signed["signed_at"]},
      ],
    }
    assert "anna@example.se" not in res.text

  async def test_says_expired_for_an_open_request_past_its_expiry_still_with_a_200(self, signing: Signing) -> None:
    link, expired, now = tokens.generate_signing_token(), uuid4(), datetime.now(UTC)
    await signing.request(expired, sent=now - timedelta(days=15), expires=now - timedelta(seconds=1))
    await signing.signer(1, "Anna Andersson", signing_request_id=expired, token_hash=link.hash)
    res = await signing.call(token=link.token)
    assert (res.status_code, res.json()["data"]["request"]["state"]) == (200, "expired")


@pytest.mark.asyncio
class TestDocument:
  async def test_answers_the_requests_own_pdf_inline_never_cached_or_sniffed(self, signing: Signing) -> None:
    res = await signing.call(path="/document")
    assert (res.status_code, res.content, res.headers["content-type"]) == (200, PDF, "application/pdf")
    assert res.headers["content-disposition"].startswith("inline")
    assert (res.headers["x-content-type-options"], res.headers["cache-control"]) == ("nosniff", "private, no-store")

  async def test_answers_the_signed_copy_as_a_download_once_sealed(self, signing: Signing, bucket: LocalDocumentsBucket) -> None:
    signed, evidence = uuid4(), uuid4()
    await signing.document(signed, bucket, name="hyresavtal-signerad.pdf")
    await signing.document(evidence, bucket, name="bevis.pdf")
    await signing.seal(signed, evidence)
    res = await signing.call(path="/document?copy=signed")
    assert res.status_code == 200
    assert res.headers["content-disposition"].startswith("attachment")
    assert "hyresavtal-signerad.pdf" in res.headers["content-disposition"]

  async def test_answers_404_for_the_signed_copy_before_the_request_is_completed_and_sealed(self, signing: Signing) -> None:
    assert (await signing.call(path="/document?copy=signed")).status_code == 404
    await signing.seal(None, None)
    assert (await signing.call(path="/document?copy=signed")).status_code == 404

  async def test_answers_404_when_the_documents_file_is_gone(self, signing: Signing, bucket: LocalDocumentsBucket) -> None:
    await bucket.remove([f"documents/{signing.company_id}/{signing.document_id}.pdf"])
    assert (await signing.call(path="/document")).status_code == 404

  async def test_reads_nothing_for_a_key_outside_the_request_company(self, signing: Signing, monkeypatch: pytest.MonkeyPatch) -> None:
    async def foreign(*_: Any) -> dict[str, Any]:
      return {"file_name": "hyresavtal.pdf", "storage_path": f"documents/{uuid4()}/user-9/avtal.pdf"}

    from api.bookkeeping import documents_bucket

    monkeypatch.setattr(ceremony.repository, "document_file", foreign)
    monkeypatch.setattr(documents_bucket, "documents_bucket", None)
    assert (await signing.call(path="/document")).status_code == 404


@pytest.mark.asyncio
class TestCeremonyRoutes:
  async def test_starts_with_the_forwarded_client_ip_and_user_agent(self, signing: Signing, bankid: Ceremony) -> None:
    res = await signing.call("POST", "/start", headers={"x-forwarded-for": "203.0.113.9, 10.0.0.1", "user-agent": "Browser/1.0"})
    assert (res.status_code, res.json()["data"]["qr_start_token"]) == (200, "qr")
    ((name, scope, kwargs),) = bankid.calls
    assert (name, kwargs) == ("start_signature", {"end_user_ip": "203.0.113.9", "user_agent": "Browser/1.0"})
    assert (scope.request["id"], scope.signer["id"]) == (str(signing.request_id), str(signing.signer_id))

  async def test_answers_the_ceremonys_refusals_in_their_envelope(self, signing: Signing, bankid: Ceremony) -> None:
    refusals = (("SIGNING_REQUEST_CLOSED", 409), ("SIGNING_RATE_LIMITED", 429), ("SIGNING_SIGNER_MISMATCH", 403), ("SIGNING_UNAVAILABLE", 403))
    for code, http in refusals:
      bankid.answers["start_signature"] = refused(code)
      res = await signing.call("POST", "/start")
      assert (res.status_code, error_code(res)) == (http, code)
    bankid.answers["poll_signature"] = refused("SIGNING_SIGNATURE_UNBOUND")
    assert (await signing.call("POST", "/poll")).status_code == 502

  async def test_polls_and_stops_the_signers_session(self, signing: Signing, bankid: Ceremony) -> None:
    polled = await signing.call("POST", "/poll")
    assert (polled.status_code, polled.json()["data"]["state"]) == (200, "pending")
    cancelled = await signing.call("POST", "/cancel")
    assert (cancelled.status_code, cancelled.json()["data"]["cancelled"]) == (200, True)
    assert [(name, scope.signer["id"]) for name, scope, _ in bankid.calls] == [
      ("poll_signature", str(signing.signer_id)),
      ("cancel_signature_session", str(signing.signer_id)),
    ]

  async def test_validates_the_decline_and_passes_its_reason_on(self, signing: Signing, bankid: Ceremony) -> None:
    for body in ({"reason": "x" * 501}, {"reason": 12}, {"reason": "ok", "extra": True}):
      assert (await signing.call("POST", "/decline", json=body)).status_code == 400
    assert bankid.calls == []
    res = await signing.call("POST", "/decline", json={"reason": "Fel belopp"})
    assert (res.status_code, res.json()["data"]["declined"]) == (200, True)
    assert bankid.calls[0][2] == {"reason": "Fel belopp"}

  async def test_answers_a_database_error_as_itself_not_as_the_aborted_transaction(self, signing: Signing, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ceremony, "start_signature", statement_timeout)
    res = await signing.call("POST", "/start")
    assert (res.status_code, error_code(res)) == (503, "TRANSIENT_ERROR")


@pytest.mark.asyncio
class TestMemberDoor:
  @pytest_asyncio.fixture
  async def member(self, signing: Signing, session: AsyncSession, user: User) -> UUID:
    """The test user as a signer of the request, their active company another one."""
    await make_company(session, user, name="Aktiva bolaget AB")
    return await signing.signer(2, "Erik Eriksson", user_id=user.id, lock_kind="member", role_label="Styrelseledamot")

  async def test_answers_401_without_a_session_before_reading_a_signer(self, app: FastAPI, member: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ceremony.repository, "signer_by_id", None)
    assert (await anonymous(app, "GET", f"/signing/me/{member}")).status_code == 401

  async def test_answers_404_for_a_malformed_signer_id_and_for_an_unknown_signer(self, client: httpx.AsyncClient, member: UUID) -> None:
    for signer_id in ("x", uuid4()):
      res = await client.get(f"/signing/me/{signer_id}")
      assert (res.status_code, error_code(res)) == (404, "NOT_FOUND")

  async def test_answers_403_for_a_signer_addressed_to_someone_else(self, client: httpx.AsyncClient, signing: Signing, member: UUID, bankid: Ceremony) -> None:
    res = await client.post(f"/signing/me/{signing.signer_id}/start")
    assert (res.status_code, error_code(res), bankid.calls) == (403, "SIGNING_NOT_SIGNER", [])

  async def test_shows_the_member_their_own_signing_whatever_company_is_active(self, client: httpx.AsyncClient, member: UUID) -> None:
    res = await client.get(f"/signing/me/{member}")
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["request"]["company_name"], data["request"]["platform_name"]) == ("Bolaget AB", "Fortknox")
    assert (data["signer"]["name"], data["signer"]["locked"]) == ("Erik Eriksson", True)

  async def test_opens_the_members_page_with_the_fiscal_year_of_the_boards_annual_report(
    self, client: httpx.AsyncClient, member: UUID, signing: Signing
  ) -> None:
    """The server half of src/app/(dashboard)/signering/[signerId]/page.tsx; no TS case."""
    page = (await client.get(f"/signing/me/{member}/page")).json()["data"]
    assert page == {"initial": (await client.get(f"/signing/me/{member}")).json()["data"], "fiscal_period_id": None}

    period_id, version_id = uuid4(), uuid4()
    await signing.sql(
      """INSERT INTO fiscal_periods (id, company_id, user_id, name, period_start, period_end)
         VALUES (:p, :c, :u, '2025', '2025-01-01', '2025-12-31')""",
      p=period_id, c=signing.company_id, u=signing.sender_id,
    )  # fmt: skip
    await signing.sql(
      """INSERT INTO annual_report_versions (id, company_id, fiscal_period_id, version_number, schema_version, framework, report_data, content_hash,
                                             status, finalized_at)
         VALUES (:v, :c, :p, 1, '1', 'k2', '{}'::jsonb, :h, 'ready_for_signature', now())""",
      v=version_id, c=signing.company_id, p=period_id, h="a" * 64,
    )  # fmt: skip
    request = await ceremony.repository.request_by_id(signing.session, str(signing.request_id))
    assert request is not None

    async def over_the_annual_report(_session: AsyncSession, _request_id: str) -> dict[str, Any]:
      return {**request, "annual_report_version_id": str(version_id)}

    with pytest.MonkeyPatch.context() as patch:
      patch.setattr(ceremony.repository, "request_by_id", over_the_annual_report)
      res = await client.get(f"/signing/me/{member}/page")
    assert res.json()["data"]["fiscal_period_id"] == str(period_id)

  async def test_starts_the_members_own_signing(self, client: httpx.AsyncClient, user: User, member: UUID, signing: Signing, bankid: Ceremony) -> None:
    res = await client.post(f"/signing/me/{member}/start", headers={"x-forwarded-for": "198.51.100.7"})
    assert res.status_code == 200
    ((_, scope, kwargs),) = bankid.calls
    assert (scope.signer["id"], scope.signer["user_id"], scope.request["id"]) == (str(member), str(user.id), str(signing.request_id))
    assert kwargs["end_user_ip"] == "198.51.100.7"

  async def test_answers_a_database_error_as_itself_not_as_the_aborted_transaction(
    self, client: httpx.AsyncClient, member: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(ceremony, "start_signature", statement_timeout)
    res = await client.post(f"/signing/me/{member}/start")
    assert (res.status_code, error_code(res)) == (503, "TRANSIENT_ERROR")


@pytest.mark.asyncio
class TestVerify:
  @pytest.fixture(autouse=True)
  def found(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"answer": None, "asked": []}

    async def verify_signed_file(_session: AsyncSession, sha: str) -> Any:
      state["asked"].append(sha)
      if isinstance(state["answer"], Exception):
        raise state["answer"]
      return state["answer"]

    monkeypatch.setattr(verify, "verify_signed_file", verify_signed_file)
    monkeypatch.setattr(signing_endpoints, "verify_limiter", create_token_rate_limiter(max=30, window_ms=600_000))
    return state

  @staticmethod
  async def post(app: FastAPI, body: Any, ip: str = "198.51.100.1") -> httpx.Response:
    return await anonymous(app, "POST", "/verifiera", json=body, headers={"x-forwarded-for": ip})

  async def test_is_400_for_anything_but_a_sha256_and_looks_nothing_up(self, app: FastAPI, client: httpx.AsyncClient, found: dict[str, Any]) -> None:
    for body in ({"sha256": "nope"}, {"sha256": SHA, "extra": 1}, {}):
      assert (await self.post(app, body)).status_code == 400
    assert found["asked"] == []

  async def test_answers_found_false_when_no_completed_signing_matches_never_cached(
    self, app: FastAPI, client: httpx.AsyncClient, found: dict[str, Any]
  ) -> None:
    res = await self.post(app, {"sha256": f" {SHA.upper()} "})
    assert (res.status_code, res.json(), res.headers["cache-control"]) == (200, {"data": {"found": False}}, "no-store")
    assert found["asked"] == [SHA]

  async def test_answers_what_the_signed_copy_prints_when_one_matches(self, app: FastAPI, client: httpx.AsyncClient, found: dict[str, Any]) -> None:
    signed = {"match": "signed_copy", "title": "Hyresavtal", "company_name": "Bolaget AB", "completed_at": "2026-10-24T12:30:00.000Z", "signers": []}
    found["answer"] = signed
    assert (await self.post(app, {"sha256": SHA})).json() == {"data": {"found": True, **signed}}

  async def test_is_429_past_30_checks_from_one_address_in_ten_minutes(self, app: FastAPI, client: httpx.AsyncClient) -> None:
    statuses = [(await self.post(app, {"sha256": SHA}, "203.0.113.77")).status_code for _ in range(31)]
    assert statuses == [200] * 30 + [429]
    assert (await self.post(app, {"sha256": SHA}, "203.0.113.78")).status_code == 200

  async def test_answers_500_in_the_error_envelope_when_the_lookup_fails(self, app: FastAPI, client: httpx.AsyncClient, found: dict[str, Any]) -> None:
    found["answer"] = RuntimeError("db down")
    res = await self.post(app, {"sha256": SHA})
    assert res.status_code == 500
    assert error_code(res)


class TestTokens:
  def test_answers_a_43_character_base64url_token_and_its_sha256_hex(self) -> None:
    token, token_hash = tokens.generate_signing_token()
    assert len(token) == 43 and tokens.is_valid_signing_token_format(token)
    assert token_hash == tokens.hash_signing_token(token) == sha256(token.encode()).hexdigest()

  def test_never_answers_the_same_token_twice_and_always_a_valid_one(self) -> None:
    made = {tokens.generate_signing_token().token for _ in range(200)}
    assert len(made) == 200
    assert all(tokens.is_valid_signing_token_format(token) for token in made)

  def test_takes_exactly_43_base64url_characters(self) -> None:
    assert tokens.is_valid_signing_token_format(f"{'A' * 20}_-{'9' * 21}")

  def test_hashes_deterministically(self) -> None:
    assert tokens.hash_signing_token("a" * 43) == tokens.hash_signing_token("a" * 43) != tokens.hash_signing_token("b" * 43)

  @pytest.mark.parametrize(
    "token", ["", "a" * 42, "a" * 44, "a" * 42 + "=", "a" * 42 + "+", "a" * 42 + "/", " " + "a" * 43, "a" * 43 + "\n", "../../etc/passwd"]
  )
  def test_refuses_another_length_padding_and_anything_around_the_token(self, token: str) -> None:
    assert not tokens.is_valid_signing_token_format(token)

  def test_puts_the_token_on_the_signers_page_without_doubling_the_slash(self) -> None:
    token = tokens.generate_signing_token().token
    assert tokens.signing_path(token) == f"/signera/{token}"
    for base in ("https://app.example.se", "https://app.example.se//"):
      assert tokens.signing_url(base, token) == f"https://app.example.se/signera/{token}"

  def test_encodes_what_is_not_a_path_character(self) -> None:
    assert tokens.signing_path("a b/c") == "/signera/a%20b%2Fc"


@pytest.mark.asyncio
class TestSenderBrand:
  async def test_answers_the_company_logo_and_the_platform_name_without_a_brand(self, signing: Signing) -> None:
    brand = await signing_sender_brand(signing.company_id, session=signing.session)
    assert brand == SigningSenderBrand("https://cdn.example.test/bolaget.png", "Fortknox")

  async def test_answers_the_brand_app_name_when_the_company_team_has_a_brand(self, signing: Signing, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    async def branded(*_: Any, **__: Any) -> Any:
      return SimpleNamespace(app_name="Byrån Ekonomi")

    monkeypatch.setattr("api.signing.brand.resolve_brand_for_company", branded)
    assert (await signing_sender_brand(signing.company_id, session=signing.session)).platform_name == "Byrån Ekonomi"

  async def test_a_mail_sent_from_a_request_carries_the_company_logo_and_the_platform(self, signing: Signing, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str | None] = []

    async def logo(url: str | None) -> None:
      asked.append(url)

    monkeypatch.setattr("api.signing.logo.resolve_signing_logo", logo)
    identity = await resolve_signing_mail_identity(signing.session, signing.company_id, "Bolaget AB")
    assert (identity.from_name, identity.platform_name, asked) == ("Bolaget AB via Fortknox", "Fortknox", ["https://cdn.example.test/bolaget.png"])

  async def test_answers_no_logo_for_a_missing_settings_row_or_a_blank_logo(self, signing: Signing) -> None:
    await signing.sql("UPDATE company_settings SET logo_url = '  ' WHERE company_id = :c", c=signing.company_id)
    assert (await signing_sender_brand(signing.company_id, session=signing.session)).logo_url is None
    await signing.sql("DELETE FROM company_settings WHERE company_id = :c", c=signing.company_id)
    assert (await signing_sender_brand(signing.company_id, session=signing.session)).logo_url is None
