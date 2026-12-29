"""Port of tests/pg/signing-requests.pg.test.ts: BankID document signing (migration 20261025200000_signing_requests.sql).

- Members read their company's requests and signers through api.signing.requests, never the token hash, the BankID session or the lease; the
  private table is no part of any answer.
- A signature is recorded only through record_signing_signature (api.signing.signature_record), which checks the request, the session and the
  lock, consumes the BankID session, fills the årsredovisning slot and completes the request, and answers a refusal's code without consuming
  anything.
- Signed rows are evidence: frozen, never deleted (nor the document under them), except by the sandbox teardown.

The SELECT policies are the company filter of the reads and the CompanyScoped hook. The refused statements of a session and of anon were grants
(PLAN 4.1 step 4): what is left of them is who may change a request through the service. The evidence and the session id are strings by type
here, so a missing part is the empty string and the refusal of a null session id has no counterpart."""

import base64
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.journal_rpc import RpcError
from api.companies.scoping import company_scope
from api.models.corporate import SigningRequest, SigningRequestSigner, SigningSignerPrivate
from api.signing.requests import cancel_signing_request, get_signing_request, list_signing_requests, remind_signer
from api.signing.signature_record import RecordedSignature, SignatureEvidence, record_signing_signature
from api.tests.annual_report.test_pg_version_enforcement import add_slot, final_version, set_status, sign, status_of
from api.tests.fixtures.pg import Seeded, refused, scalar, seed_company, step
from api.tests.integrity.share_register_rows import member_of, operation, refuses
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def sha(seed: str) -> str:
  return hashlib.sha256(seed.encode()).hexdigest()


PN_HASH = sha("199001011239")
ERIK_HASH = sha("198112189876")
VISIBLE = "# Signera dokument\n\nJag signerar *Hyresavtal* för Test AB."
XML = base64.b64encode(b"<Signature><SignedInfo/></Signature>").decode()
OCSP = base64.b64encode(b"ocsp-response").decode()


def bankid_session() -> str:
  return f"sess-{uuid4()}"


def evidence(**overrides: str) -> SignatureEvidence:
  complete = {
    "given_name": "Anna",
    "surname": "Andersson",
    "personnummer_hash": PN_HASH,
    # The display form api.signing.ceremony writes (mask_personnummer).
    "personnummer_masked": "19900101-XXXX",
    "completed_at": datetime.now(UTC).isoformat(),
    "user_visible_data": VISIBLE,
    "signature_xml": XML,
    "ocsp_response": OCSP,
  }
  return {**complete, **overrides}  # type: ignore[typeddict-item, return-value]


@dataclass
class Request:
  owner: Seeded
  document_id: UUID
  id: UUID
  signers: list[UUID]
  sessions: list[str]


async def execute(session: AsyncSession, sql: str, **params: Any) -> int:
  return (await session.execute(text(sql), params)).rowcount  # type: ignore[attr-defined, no-any-return]


async def row(session: AsyncSession, sql: str, **params: Any) -> dict[str, Any]:
  return dict((await session.execute(text(sql), params)).mappings().one())


def document_hash(document_id: UUID) -> str:
  return sha(f"pdf-{document_id}")


async def insert_pdf(session: AsyncSession, owner: Seeded, file_name: str = "hyresavtal.pdf") -> UUID:
  document_id = uuid4()
  await execute(
    session,
    """INSERT INTO document_attachments (id, user_id, company_id, file_name, mime_type, file_size_bytes, storage_path, sha256_hash, upload_source)
       VALUES (:id, :u, :c, :name, 'application/pdf', 2048, :path, :hash, 'file_upload')""",
    id=document_id,
    u=owner.user_id,
    c=owner.company_id,
    name=file_name,
    path=f"documents/{owner.company_id}/{document_id}.pdf",
    hash=document_hash(document_id),
  )
  return document_id


async def insert_request(session: AsyncSession, owner: Seeded, document_id: UUID, *, version_id: UUID | None = None, expired: bool = False) -> UUID:
  now = datetime.now(UTC)
  created_at, expires_at = (now - timedelta(days=20), now - timedelta(days=1)) if expired else (now, now + timedelta(days=14))
  return await scalar(
    session,
    """INSERT INTO signing_requests
         (company_id, created_by, created_via, document_id, document_sha256, title, annual_report_version_id, created_at, expires_at)
       VALUES (:c, :u, 'app', :doc, :hash, 'Hyresavtal', :version, :created, :expires) RETURNING id""",
    c=owner.company_id,
    u=owner.user_id,
    doc=document_id,
    hash=document_hash(document_id),
    version=version_id,
    created=created_at,
    expires=expires_at,
  )


async def insert_signer(
  session: AsyncSession,
  company_id: UUID,
  request_id: UUID,
  position: int = 1,
  *,
  user_id: UUID | None = None,
  lock_kind: str = "none",
  session_id: str | None = None,
  slot_id: UUID | None = None,
) -> UUID:
  return await scalar(
    session,
    """INSERT INTO signing_request_signers
         (company_id, signing_request_id, position, name, email, user_id, lock_kind, annual_report_signature_id,
          token_hash, bankid_session_id, bankid_session_started_at)
       VALUES (:c, :r, :position, :name, :email, :u, :lock, :slot, :token, :bankid, :started) RETURNING id""",
    c=company_id,
    r=request_id,
    position=position,
    name=f"Undertecknare {position}",
    email=f"signer-{position}-{uuid4()}@example.se",
    u=user_id,
    lock=lock_kind,
    slot=slot_id,
    token=sha(f"token-{uuid4()}"),
    bankid=session_id,
    started=datetime.now(UTC) if session_id else None,
  )


async def insert_lock(session: AsyncSession, signer_id: UUID, company_id: UUID, personnummer_hash: str = PN_HASH) -> None:
  """A personnummer lock as create_signing_request stores it: the hash and a ciphertext."""
  await execute(
    session,
    """INSERT INTO signing_signer_private (signer_id, company_id, lock_personnummer_hash, lock_personnummer_encrypted)
       VALUES (:s, :c, :hash, :encrypted)""",
    s=signer_id,
    c=company_id,
    hash=personnummer_hash,
    encrypted=b"\x01\x02",
  )


async def insert_bankid_login(session: AsyncSession, user_id: UUID, personnummer_hash: str) -> None:
  sql = "INSERT INTO bankid_identities (user_id, personal_number_hash, personal_number_enc) VALUES (:u, :hash, :enc)"
  await execute(session, sql, u=user_id, hash=personnummer_hash, enc=b"\x00")


async def record(session: AsyncSession, signer_id: UUID, session_id: str, signed: SignatureEvidence | None = None) -> RecordedSignature | str:
  return await record_signing_signature(session, signer_id, session_id, signed or evidence())


async def recorded(session: AsyncSession, signer_id: UUID, session_id: str, signed: SignatureEvidence | None = None) -> RecordedSignature:
  result = await record(session, signer_id, session_id, signed)
  assert not isinstance(result, str), result
  return result


async def consumed(session: AsyncSession, session_id: str) -> int:
  return await scalar(session, "SELECT count(*) FROM bankid_consumed_sessions WHERE session_id = :id", id=session_id)


async def signer_state(session: AsyncSession, signer_id: UUID) -> dict[str, Any]:
  return await row(session, "SELECT * FROM signing_request_signers WHERE id = :id", id=signer_id)


async def assert_pending(session: AsyncSession, signer_id: UUID) -> None:
  state = await signer_state(session, signer_id)
  assert (state["status"], state["signed_at"]) == ("pending", None)


async def private_state(session: AsyncSession, signer_id: UUID) -> dict[str, Any] | None:
  found = (await session.execute(text("SELECT * FROM signing_signer_private WHERE signer_id = :id"), {"id": signer_id})).mappings().one_or_none()
  return dict(found) if found is not None else None


async def request_state(session: AsyncSession, request_id: UUID) -> dict[str, Any]:
  return await row(session, "SELECT * FROM signing_requests WHERE id = :id", id=request_id)


async def count_where(session: AsyncSession, table: str, column: str, value: UUID) -> int:
  return await scalar(session, f"SELECT count(*) FROM {table} WHERE {column} = :v", v=value)


async def plain_request(session: AsyncSession, signers: int = 2) -> Request:
  """A plain request over one PDF with `signers` signers, each in a BankID session of their own."""
  owner = await seed_company(session)
  document_id = await insert_pdf(session, owner)
  request_id = await insert_request(session, owner, document_id)
  sessions = [bankid_session() for _ in range(signers)]
  ids = [await insert_signer(session, owner.company_id, request_id, n, session_id=s) for n, s in enumerate(sessions, 1)]
  return Request(owner, document_id, request_id, ids, sessions)


async def completed_request(session: AsyncSession) -> Request:
  request = await plain_request(session)
  for signer_id, session_id in zip(request.signers, request.sessions, strict=True):
    await recorded(session, signer_id, session_id, evidence(personnummer_hash=sha(f"pn-{uuid4()}")))
  return request


async def annual_report_request(session: AsyncSession, *names: str) -> tuple[Request, UUID, list[UUID]]:
  """A request over a locked årsredovisning version, one signer per slot; the first signer is a member of the company, the second is not."""
  owner = await seed_company(session)
  slots = [await add_slot(session, owner, (f"Styrelseledamot {n}", name)) for n, name in enumerate(names, 1)]
  version = await final_version(session, owner)
  assert version.status == "ready_for_signature"
  document_id = await insert_pdf(session, owner, "arsredovisning-2025.pdf")
  request_id = await insert_request(session, owner, document_id, version_id=version.id)
  sessions = [bankid_session() for _ in slots]
  signers = [
    await insert_signer(session, owner.company_id, request_id, n, slot_id=slot, session_id=s, user_id=owner.user_id if n == 1 else None)
    for n, (slot, s) in enumerate(zip(slots, sessions, strict=True), 1)
  ]
  return Request(owner, document_id, request_id, signers, sessions), version.id, slots


async def seal(session: AsyncSession, request: Request) -> tuple[UUID, UUID]:
  signed = await insert_pdf(session, request.owner, "hyresavtal-signerad.pdf")
  package = await insert_pdf(session, request.owner, "hyresavtal-bevispaket.zip")
  sql = "UPDATE signing_requests SET signed_document_id = :signed, evidence_document_id = :package WHERE id = :id"
  assert await execute(session, sql, id=request.id, signed=signed, package=package) == 1
  return signed, package


async def cancel(session: AsyncSession, request_id: UUID) -> None:
  await execute(session, "UPDATE signing_requests SET status = 'cancelled', cancelled_at = now() WHERE id = :id", id=request_id)


def has(state: Mapping[str, Any] | None, **expected: Any) -> bool:
  assert state is not None
  assert {key: state[key] for key in expected} == expected
  return True


class TestWhoReadsAndWrites:
  async def test_lets_every_member_read_the_companys_requests_and_signers_never_the_token_hash_the_session_the_lease_or_the_private_table(
    self, session: AsyncSession
  ) -> None:
    request = await plain_request(session)
    owner = request.owner
    await insert_lock(session, request.signers[1], owner.company_id)
    withheld = [PN_HASH, *request.sessions, *[(await signer_state(session, s))["token_hash"] for s in request.signers]]
    for user_id in (owner.user_id, await member_of(session, owner, "viewer")):
      async with company_scope(session, user_id, owner.company_id):
        (view,) = await list_signing_requests(operation(session, owner, user_id))
      assert (view["signing_request_id"], view["state"], view["document_sha256"]) == (str(request.id), "open", document_hash(request.document_id))
      assert {s["signer_id"] for s in view["signers"]} == {str(s) for s in request.signers}
      for signer in view["signers"]:
        assert not {"token_hash", "bankid_session_id", "poll_lease_until", "lock_personnummer_hash", "lock_personnummer_encrypted"} & signer.keys()
      assert not [value for value in withheld if value in str(view)]

  async def test_hides_a_companys_requests_and_signers_from_the_owner_of_another_company(self, session: AsyncSession) -> None:
    request = await plain_request(session, 1)
    await insert_lock(session, request.signers[0], request.owner.company_id)
    other = await seed_company(session)
    async with company_scope(session, other.user_id, other.company_id):
      ctx = operation(session, other, other.user_id)
      assert await list_signing_requests(ctx) == []
      assert (await get_signing_request(ctx, str(request.id))).code == "SIGNING_REQUEST_NOT_FOUND"
      for column in (SigningRequest.id, SigningRequestSigner.id, SigningSignerPrivate.signer_id):
        assert list(await session.scalars(select(column))) == []

  async def test_keeps_a_request_from_the_changes_of_a_member_who_did_not_send_it_and_of_another_company(self, session: AsyncSession) -> None:
    request = await plain_request(session, 1)
    owner, other = request.owner, await seed_company(session)
    for company, user_id, code in (
      (owner, await member_of(session, owner, "viewer"), "FORBIDDEN"),
      (owner, await member_of(session, owner, "member"), "FORBIDDEN"),
      (other, other.user_id, "SIGNING_REQUEST_NOT_FOUND"),
    ):
      async with company_scope(session, user_id, company.company_id):
        ctx = operation(session, company, user_id)
        assert (await cancel_signing_request(ctx, str(request.id))).code == code
        assert (await remind_signer(ctx, str(request.id), str(request.signers[0]))).code == code
    assert has(await request_state(session, request.id), status="open")
    assert await consumed(session, request.sessions[0]) == 0


class TestSigners:
  async def test_starts_every_signer_pending_a_signer_is_never_inserted_signed_or_declined(self, session: AsyncSession) -> None:
    request = await plain_request(session, 0)
    for columns, values in (
      ("status, signed_at, bankid_given_name, bankid_surname, user_visible_data", "'signed', now(), 'Anna', 'Andersson', 'text'"),
      ("status, declined_at", "'declined', now()"),
    ):
      await refuses(
        session,
        f"INSERT INTO signing_request_signers (company_id, signing_request_id, position, name, token_hash, {columns}) VALUES (:c, :r, 1, 'Anna', :t, {values})",
        "SIGNING_SIGNATURE_RPC_ONLY",
        c=request.owner.company_id,
        r=request.id,
        t=sha(str(uuid4())),
      )

  async def test_refuses_a_signer_whose_company_is_not_the_requests(self, session: AsyncSession) -> None:
    request, other = await plain_request(session, 0), await seed_company(session)
    async with refused(session, "SIGNING_SIGNER_COMPANY_MISMATCH"):
      await insert_signer(session, other.company_id, request.id)

  async def test_takes_a_slot_on_an_arsredovisning_request_only_and_one_on_every_signer_of_it(self, session: AsyncSession) -> None:
    plain = await plain_request(session, 0)
    async with refused(session, "SIGNING_SIGNER_SLOT_MISMATCH"):
      await insert_signer(session, plain.owner.company_id, plain.id, slot_id=uuid4())
    report, _, _ = await annual_report_request(session, "Anna Andersson")
    async with refused(session, "SIGNING_SIGNER_SLOT_MISMATCH"):
      await insert_signer(session, report.owner.company_id, report.id, 2)

  async def test_refuses_a_write_that_marks_a_signer_signed_outside_record_signing_signature(self, session: AsyncSession) -> None:
    request = await plain_request(session, 1)
    await refuses(
      session,
      """UPDATE signing_request_signers
         SET status = 'signed', signed_at = now(), bankid_given_name = 'Anna', bankid_surname = 'Andersson', user_visible_data = 'text' WHERE id = :id""",
      "SIGNING_SIGNATURE_RPC_ONLY",
      id=request.signers[0],
    )
    await assert_pending(session, request.signers[0])

  async def test_refuses_a_signature_written_to_the_private_table_outside_record_signing_signature(self, session: AsyncSession) -> None:
    request = await plain_request(session)
    await refuses(
      session,
      """INSERT INTO signing_signer_private (signer_id, company_id, bankid_personnummer_hash, signature_xml, ocsp_response, bankid_session_id)
         VALUES (:id, :c, :hash, 'xml', 'ocsp', 'sess')""",
      "SIGNING_SIGNATURE_RPC_ONLY",
      id=request.signers[0],
      c=request.owner.company_id,
      hash=PN_HASH,
    )
    await insert_lock(session, request.signers[1], request.owner.company_id)
    await refuses(
      session,
      """UPDATE signing_signer_private
         SET bankid_personnummer_hash = :hash, signature_xml = 'xml', ocsp_response = 'ocsp', bankid_session_id = 'sess' WHERE signer_id = :id""",
      "SIGNING_SIGNATURE_RPC_ONLY",
      id=request.signers[1],
      hash=PN_HASH,
    )

  async def test_lets_the_server_change_a_pending_signers_link_session_and_address_never_who_the_signer_is(self, session: AsyncSession) -> None:
    request = await plain_request(session, 1)
    updated = await execute(
      session,
      """UPDATE signing_request_signers
         SET token_hash = :t, bankid_session_id = NULL, poll_lease_until = now(), email = 'ny@example.se', last_reminded_at = now() WHERE id = :id""",
      id=request.signers[0],
      t=sha(str(uuid4())),
    )
    assert updated == 1
    for change in ("name = 'Någon annan'", "position = 7", "lock_kind = 'personnummer'", "role_label = 'VD'", "signing_request_id = gen_random_uuid()"):
      await refuses(session, f"UPDATE signing_request_signers SET {change} WHERE id = :id", "SIGNING_SIGNER_FROZEN", id=request.signers[0])


class TestRecordSigningSignature:
  async def test_records_both_signatures_of_a_plain_request_and_completes_it_with_the_last(self, session: AsyncSession) -> None:
    request = await plain_request(session)
    (anna, erik), sessions = request.signers, request.sessions

    first = await recorded(session, anna, sessions[0], evidence(given_name="  Anna ", surname=" Andersson  "))
    assert first["completed"] is False
    assert datetime.fromisoformat(first["signed_at"]) == (await signer_state(session, anna))["signed_at"]
    assert has(await request_state(session, request.id), status="open", completed_at=None)

    eriks = evidence(given_name="Erik", surname="Eriksson", personnummer_hash=ERIK_HASH, personnummer_masked="XXXXXXXX-9876")
    assert (await recorded(session, erik, sessions[1], eriks))["completed"] is True
    completed = await request_state(session, request.id)
    assert completed["status"] == "completed"
    assert completed["completed_at"] is not None

    signed = await signer_state(session, anna)
    names = {"bankid_given_name": "Anna", "bankid_surname": "Andersson"}
    assert has(signed, status="signed", user_visible_data=VISIBLE, poll_lease_until=None, last_error_code=None, **names)
    assert signed["signed_at"] is not None
    assert has(await signer_state(session, erik), status="signed", bankid_given_name="Erik", bankid_surname="Eriksson")

    assert has(
      await private_state(session, anna),
      signature_xml=XML,
      ocsp_response=OCSP,
      bankid_personnummer_hash=PN_HASH,
      personnummer_masked="19900101-XXXX",
      bankid_session_id=sessions[0],
    )
    # The form signatures were recorded with before 2026-11-17 is still accepted.
    earlier = {"bankid_personnummer_hash": ERIK_HASH, "personnummer_masked": "XXXXXXXX-9876", "bankid_session_id": sessions[1]}
    assert has(await private_state(session, erik), **earlier)
    assert [await consumed(session, s) for s in sessions] == [1, 1]

  async def test_records_a_personnummer_locked_signer_whose_bankid_is_that_person_and_drops_the_lock_ciphertext(self, session: AsyncSession) -> None:
    request, session_id = await plain_request(session, 0), bankid_session()
    signer_id = await insert_signer(session, request.owner.company_id, request.id, lock_kind="personnummer", session_id=session_id)
    await insert_lock(session, signer_id, request.owner.company_id)

    assert (await recorded(session, signer_id, session_id))["completed"] is True
    assert has(
      await private_state(session, signer_id),
      lock_personnummer_hash=PN_HASH,
      lock_personnummer_encrypted=None,
      bankid_personnummer_hash=PN_HASH,
      bankid_session_id=session_id,
    )

  async def test_records_a_member_locked_signer_whose_bankid_login_is_that_person(self, session: AsyncSession) -> None:
    request, session_id = await plain_request(session, 0), bankid_session()
    member_id, member_hash = await member_of(session, request.owner, "member"), sha(f"pn-member-{uuid4()}")
    await insert_bankid_login(session, member_id, member_hash)
    signer_id = await insert_signer(session, request.owner.company_id, request.id, user_id=member_id, lock_kind="member", session_id=session_id)
    assert (await recorded(session, signer_id, session_id, evidence(personnummer_hash=member_hash)))["completed"] is True

  async def test_answers_signing_evidence_incomplete_for_any_missing_part_of_the_evidence_consuming_nothing(self, session: AsyncSession) -> None:
    request = await plain_request(session, 1)
    incomplete: tuple[dict[str, str], ...] = (
      {"personnummer_hash": ""},
      {"personnummer_hash": "not-a-hash"},
      {"personnummer_hash": PN_HASH.upper()},
      {"given_name": "   "},
      {"surname": ""},
      {"user_visible_data": ""},
      {"signature_xml": ""},
      {"ocsp_response": ""},
      {"completed_at": ""},
    )
    for missing in incomplete:
      assert await record(session, request.signers[0], request.sessions[0], evidence(**missing)) == "SIGNING_EVIDENCE_INCOMPLETE", missing
    assert await consumed(session, request.sessions[0]) == 0
    await assert_pending(session, request.signers[0])

  async def test_answers_signing_signer_not_found_for_an_unknown_signer(self, session: AsyncSession) -> None:
    session_id = bankid_session()
    assert await record(session, uuid4(), session_id) == "SIGNING_SIGNER_NOT_FOUND"
    assert await consumed(session, session_id) == 0

  async def test_answers_signing_request_closed_for_a_cancelled_a_declined_a_completed_and_an_expired_request(self, session: AsyncSession) -> None:
    cancelled = await plain_request(session, 1)
    await cancel(session, cancelled.id)
    assert await record(session, cancelled.signers[0], cancelled.sessions[0]) == "SIGNING_REQUEST_CLOSED"
    assert await consumed(session, cancelled.sessions[0]) == 0

    declined = await plain_request(session)
    await execute(session, "UPDATE signing_requests SET status = 'declined', declined_at = now() WHERE id = :id", id=declined.id)
    assert await record(session, declined.signers[1], declined.sessions[1]) == "SIGNING_REQUEST_CLOSED"

    completed = await completed_request(session)
    assert await record(session, completed.signers[0], completed.sessions[0]) == "SIGNING_REQUEST_CLOSED"

    owner, session_id = await seed_company(session), bankid_session()
    expired_id = await insert_request(session, owner, await insert_pdf(session, owner), expired=True)
    signer_id = await insert_signer(session, owner.company_id, expired_id, session_id=session_id)
    assert await record(session, signer_id, session_id) == "SIGNING_REQUEST_CLOSED"
    assert await consumed(session, session_id) == 0
    await assert_pending(session, signer_id)

  async def test_answers_signing_signer_not_pending_for_a_signer_who_already_signed(self, session: AsyncSession) -> None:
    request = await plain_request(session)
    await recorded(session, request.signers[0], request.sessions[0])
    assert await record(session, request.signers[0], request.sessions[0]) == "SIGNING_SIGNER_NOT_PENDING"

  async def test_answers_signing_session_mismatch_for_a_session_that_is_not_the_signers_latest_consuming_neither(self, session: AsyncSession) -> None:
    request, stale = await plain_request(session, 1), bankid_session()
    assert await record(session, request.signers[0], stale) == "SIGNING_SESSION_MISMATCH"
    assert [await consumed(session, s) for s in (stale, request.sessions[0])] == [0, 0]

    idle_request = await plain_request(session, 0)
    idle = await insert_signer(session, idle_request.owner.company_id, idle_request.id)
    assert await record(session, idle, stale) == "SIGNING_SESSION_MISMATCH"

  async def test_answers_signing_signer_mismatch_for_a_personnummer_lock_signed_with_another_bankid_and_a_lock_that_is_missing(
    self, session: AsyncSession
  ) -> None:
    request, session_id = await plain_request(session, 0), bankid_session()
    company_id = request.owner.company_id
    signer_id = await insert_signer(session, company_id, request.id, lock_kind="personnummer", session_id=session_id)
    await insert_lock(session, signer_id, company_id, ERIK_HASH)
    assert await record(session, signer_id, session_id) == "SIGNING_SIGNER_MISMATCH"
    assert await consumed(session, session_id) == 0
    assert has(await private_state(session, signer_id), signature_xml=None, lock_personnummer_encrypted=b"\x01\x02")

    unlocked_session = bankid_session()
    no_lock_row = await insert_signer(session, company_id, request.id, 2, lock_kind="personnummer", session_id=unlocked_session)
    assert await record(session, no_lock_row, unlocked_session) == "SIGNING_SIGNER_MISMATCH"
    assert await consumed(session, unlocked_session) == 0

  async def test_answers_signing_signer_mismatch_for_a_member_lock_without_a_matching_bankid_login(self, session: AsyncSession) -> None:
    request, session_id = await plain_request(session, 0), bankid_session()
    member_id = await member_of(session, request.owner, "member")
    signer_id = await insert_signer(session, request.owner.company_id, request.id, user_id=member_id, lock_kind="member", session_id=session_id)
    # No BankID login at all.
    assert await record(session, signer_id, session_id) == "SIGNING_SIGNER_MISMATCH"
    # A login, but of another person.
    await insert_bankid_login(session, member_id, sha(f"pn-other-{uuid4()}"))
    assert await record(session, signer_id, session_id) == "SIGNING_SIGNER_MISMATCH"
    assert await consumed(session, session_id) == 0
    await assert_pending(session, signer_id)

  async def test_answers_signing_session_consumed_for_a_bankid_session_that_already_signed_and_records_nothing(self, session: AsyncSession) -> None:
    request = await plain_request(session)
    (first, second), (used, _) = request.signers, request.sessions
    await recorded(session, first, used)
    # The second signer presents the first signer's session.
    await execute(session, "UPDATE signing_request_signers SET bankid_session_id = :s WHERE id = :id", id=second, s=used)
    assert await record(session, second, used, evidence(personnummer_hash=ERIK_HASH)) == "SIGNING_SESSION_CONSUMED"
    await assert_pending(session, second)
    assert await private_state(session, second) is None
    assert await consumed(session, used) == 1

    # A session consumed elsewhere (a BankID login) cannot sign either.
    other = await plain_request(session, 1)
    await execute(session, "INSERT INTO bankid_consumed_sessions (session_id) VALUES (:s)", s=other.sessions[0])
    assert await record(session, other.signers[0], other.sessions[0]) == "SIGNING_SESSION_CONSUMED"
    await assert_pending(session, other.signers[0])

  async def test_stores_the_mask_in_the_display_form_or_the_earlier_one_never_a_personnummer_in_clear(self, session: AsyncSession) -> None:
    # Birth date visible and the last four hidden (12 and 10 digits), all hidden for a value that is neither, and the form stored until now.
    for mask in ("19900101-XXXX", "900101-XXXX", "XXXXXXXX-XXXX", "XXXXXXXX-1239", "XXXXXX-1239"):
      request = await plain_request(session, 1)
      assert (await recorded(session, request.signers[0], request.sessions[0], evidence(personnummer_masked=mask)))["completed"] is True
      assert has(await private_state(session, request.signers[0]), personnummer_masked=mask)
    for clear in ("199001011239", "19900101-1239", "900101-1239", "19900101-XXX", "19900101-xxxx"):
      request = await plain_request(session, 1)
      with pytest.raises(RpcError, match="signing_signer_private_personnummer_masked_check"):
        await record(session, request.signers[0], request.sessions[0], evidence(personnummer_masked=clear))
      await assert_pending(session, request.signers[0])
      assert await private_state(session, request.signers[0]) is None

  async def test_rolls_the_session_consumption_back_with_everything_else_when_a_write_after_it_fails(self, session: AsyncSession) -> None:
    request = await plain_request(session, 1)
    (signer_id,), (session_id,) = request.signers, request.sessions
    with pytest.raises(RpcError, match="check constraint"):
      await record(session, signer_id, session_id, evidence(personnummer_masked="XXXX-12"))
    assert await consumed(session, session_id) == 0
    await assert_pending(session, signer_id)
    assert await private_state(session, signer_id) is None
    # The same session still signs once the evidence is right.
    assert (await recorded(session, signer_id, session_id))["completed"] is True


class TestSignedEvidenceIsFrozen:
  async def test_freezes_a_signed_signer_and_its_private_row(self, session: AsyncSession) -> None:
    signer_id = (await completed_request(session)).signers[0]
    for change, code in (
      ("email = 'ny@example.se'", "SIGNING_SIGNER_FINAL"),
      ("last_error_code = 'X'", "SIGNING_SIGNER_FINAL"),
      ("bankid_given_name = 'Annan'", "SIGNING_SIGNER_FINAL"),
      ("name = 'Annan'", "SIGNING_SIGNER_FROZEN"),
    ):
      await refuses(session, f"UPDATE signing_request_signers SET {change} WHERE id = :id", code, id=signer_id)
    for change in ("ocsp_response = 'annan'", "personnummer_masked = NULL"):
      await refuses(session, f"UPDATE signing_signer_private SET {change} WHERE signer_id = :id", "SIGNING_SIGNER_FINAL", id=signer_id)
    other = await seed_company(session)
    move = "UPDATE signing_signer_private SET company_id = :c WHERE signer_id = :id"
    await refuses(session, move, "SIGNING_SIGNER_FROZEN", id=signer_id, c=other.company_id)
    assert has(await signer_state(session, signer_id), status="signed", bankid_given_name="Anna")

  async def test_freezes_what_a_request_is_while_it_is_open(self, session: AsyncSession) -> None:
    request = await plain_request(session, 1)
    for change in (
      "title = 'Ett annat avtal'",
      "document_sha256 = repeat('0', 64)",
      "expires_at = expires_at + interval '1 day'",
      "message = 'Ny text'",
      "created_via = 'mcp'",
    ):
      await refuses(session, f"UPDATE signing_requests SET {change} WHERE id = :id", "SIGNING_REQUEST_FROZEN", id=request.id)

  async def test_lets_a_completed_request_take_its_sealed_copies_once_and_nothing_else(self, session: AsyncSession) -> None:
    request = await completed_request(session)
    await seal(session, request)
    again = await insert_pdf(session, request.owner, "annan.pdf")
    for column in ("signed_document_id", "evidence_document_id"):
      await refuses(session, f"UPDATE signing_requests SET {column} = :doc WHERE id = :id", "SIGNING_REQUEST_CLOSED", id=request.id, doc=again)
    for change, code in (
      ("status = 'open', completed_at = NULL", "SIGNING_REQUEST_CLOSED"),
      ("status = 'cancelled', completed_at = NULL, cancelled_at = now()", "SIGNING_REQUEST_CLOSED"),
      ("title = 'Nytt'", "SIGNING_REQUEST_FROZEN"),
    ):
      await refuses(session, f"UPDATE signing_requests SET {change} WHERE id = :id", code, id=request.id)

  async def test_keeps_a_cancelled_request_closed_and_without_sealed_copies(self, session: AsyncSession) -> None:
    request = await plain_request(session, 1)
    await cancel(session, request.id)
    await refuses(session, "UPDATE signing_requests SET status = 'open', cancelled_at = NULL WHERE id = :id", "SIGNING_REQUEST_CLOSED", id=request.id)
    copy = await insert_pdf(session, request.owner, "kopia.pdf")
    await refuses(session, "UPDATE signing_requests SET signed_document_id = :doc WHERE id = :id", "check constraint", id=request.id, doc=copy)


class TestDeletes:
  async def test_never_deletes_a_request_someone_signed_its_signed_signer_the_signature_or_its_document(self, session: AsyncSession) -> None:
    request = await plain_request(session)
    signer_id = request.signers[0]
    await recorded(session, signer_id, request.sessions[0])
    for table, column, value, code in (
      ("signing_requests", "id", request.id, "SIGNING_REQUEST_DELETE_BLOCKED"),
      ("document_attachments", "id", request.document_id, "SIGNING_REQUEST_DELETE_BLOCKED"),
      ("signing_request_signers", "id", signer_id, "SIGNING_SIGNER_DELETE_BLOCKED"),
      ("signing_signer_private", "signer_id", signer_id, "SIGNING_SIGNATURE_DELETE_BLOCKED"),
    ):
      await refuses(session, f"DELETE FROM {table} WHERE {column} = :v", code, v=value)
      assert await count_where(session, table, column, value) == 1
    assert await count_where(session, "signing_request_signers", "signing_request_id", request.id) == 2

  async def test_never_deletes_the_sealed_copies_of_a_completed_request(self, session: AsyncSession) -> None:
    for document_id in await seal(session, await completed_request(session)):
      await refuses(session, "DELETE FROM document_attachments WHERE id = :id", "SIGNING_REQUEST_DELETE_BLOCKED", id=document_id)

  async def test_deletes_a_request_nobody_signed_together_with_its_document_its_signers_and_their_locks(self, session: AsyncSession) -> None:
    request = await plain_request(session)
    await insert_lock(session, request.signers[0], request.owner.company_id)
    assert await execute(session, "DELETE FROM document_attachments WHERE id = :id", id=request.document_id) == 1
    assert await count_where(session, "signing_requests", "id", request.id) == 0
    assert await count_where(session, "signing_request_signers", "signing_request_id", request.id) == 0
    assert await count_where(session, "signing_signer_private", "signer_id", request.signers[0]) == 0

  async def test_lets_the_teardown_flag_set_by_hand_delete_nothing_signed_in_a_company_that_is_not_a_sandbox(self, session: AsyncSession) -> None:
    request = await completed_request(session)
    async with refused(session, "SIGNING_REQUEST_DELETE_BLOCKED"):
      await session.execute(text("SELECT set_config('gnubok.sandbox_cleanup', 'true', true)"))
      await execute(session, "DELETE FROM signing_requests WHERE id = :id", id=request.id)
    assert await count_where(session, "signing_requests", "id", request.id) == 1

  async def test_lets_cleanup_sandbox_user_tear_down_a_sandbox_company_with_a_completed_request(self, session: AsyncSession) -> None:
    owner, session_id = await seed_company(session), bankid_session()
    await execute(session, "INSERT INTO company_settings (user_id, company_id, is_sandbox) VALUES (:u, :c, true)", u=owner.user_id, c=owner.company_id)
    document_id = await insert_pdf(session, owner)
    request_id = await insert_request(session, owner, document_id)
    signer_id = await insert_signer(session, owner.company_id, request_id, session_id=session_id, user_id=owner.user_id)
    assert (await recorded(session, signer_id, session_id))["completed"] is True
    await seal(session, Request(owner, document_id, request_id, [signer_id], [session_id]))

    await session.execute(text("SELECT cleanup_sandbox_user(:u)"), {"u": owner.user_id})

    for table, column, value in (
      ("signing_requests", "id", request_id),
      ("signing_request_signers", "id", signer_id),
      ("signing_signer_private", "signer_id", signer_id),
      ("document_attachments", "company_id", owner.company_id),
      ("users", "id", owner.user_id),
    ):
      assert await count_where(session, table, column, value) == 0, table


async def slot_state(session: AsyncSession, slot_id: UUID) -> dict[str, Any]:
  return await row(session, "SELECT * FROM arsredovisning_signature_requests WHERE id = :id", id=slot_id)


class TestAnArsredovisningRequest:
  async def test_fills_each_signature_slot_of_the_locked_version_and_signs_the_version_with_the_last_signature(self, session: AsyncSession) -> None:
    request, version_id, slots = await annual_report_request(session, "Anna Andersson", "Erik Eriksson")
    (anna, erik), sessions = request.signers, request.sessions

    assert (await recorded(session, anna, sessions[0]))["completed"] is False
    first = await slot_state(session, slots[0])
    reference = f"receipt:signing/{request.id}/{anna}"
    assert has(first, status="signed", signing_method="bankid", evidence_reference=reference, evidence_recorded_by=request.owner.user_id)
    assert None not in (first["signed_at"], first["evidence_recorded_at"])
    assert has(
      first["bankid_signature_data"],
      signing_request_id=str(request.id),
      signing_signer_id=str(anna),
      given_name="Anna",
      surname="Andersson",
      document_sha256=document_hash(request.document_id),
    )
    assert has(await slot_state(session, slots[1]), status="pending", signing_method=None)
    assert await status_of(session, version_id) == "ready_for_signature"

    eriks = evidence(given_name="Erik", surname="Eriksson", personnummer_hash=ERIK_HASH)
    assert (await recorded(session, erik, sessions[1], eriks))["completed"] is True
    second = await slot_state(session, slots[1])
    # The second signer is no member: nobody in the company recorded it.
    reference = f"receipt:signing/{request.id}/{erik}"
    assert has(second, status="signed", signing_method="bankid", evidence_reference=reference, evidence_recorded_by=None)
    assert has(second["bankid_signature_data"], signing_signer_id=str(erik), given_name="Erik")
    assert await status_of(session, version_id) == "signed"
    assert has(await request_state(session, request.id), status="completed")

  async def test_answers_signing_subject_changed_once_the_version_is_superseded_consuming_nothing_and_leaving_the_slot_pending(
    self, session: AsyncSession
  ) -> None:
    request, version_id, slots = await annual_report_request(session, "Anna Andersson", "Erik Eriksson")
    await set_status(session, version_id, "superseded")
    assert await record(session, request.signers[0], request.sessions[0]) == "SIGNING_SUBJECT_CHANGED"
    assert await consumed(session, request.sessions[0]) == 0
    await assert_pending(session, request.signers[0])
    assert has(await slot_state(session, slots[0]), status="pending")

  async def test_rolls_everything_back_the_session_too_when_the_slot_was_signed_another_way_first(self, session: AsyncSession) -> None:
    request, _, slots = await annual_report_request(session, "Anna Andersson", "Erik Eriksson")
    await sign(session, slots[0], request.owner.user_id)
    with pytest.raises(RpcError, match="SIGNING_SLOT_NOT_PENDING"):
      await record(session, request.signers[0], request.sessions[0])
    assert await consumed(session, request.sessions[0]) == 0
    await assert_pending(session, request.signers[0])
    assert await private_state(session, request.signers[0]) is None


class TestTheSignersAuditTrail:
  async def test_leaves_the_withheld_columns_out_of_audit_log_and_writes_nothing_for_a_poll_lease(self, session: AsyncSession) -> None:
    signer_id = (await plain_request(session, 1)).signers[0]

    async def audit() -> list[tuple[dict[str, Any] | None, dict[str, Any] | None]]:
      sql = """SELECT old_state, new_state FROM audit_log WHERE table_name = 'signing_request_signers' AND record_id = :id
               ORDER BY created_at, xmin::text::bigint"""
      return [(old, new) for old, new in await session.execute(text(sql), {"id": signer_id})]

    async def update(change: str, **params: Any) -> None:
      await step(session, text(f"UPDATE signing_request_signers SET {change} WHERE id = :id"), {"id": signer_id, **params})

    ((_, inserted),) = await audit()
    assert inserted is not None
    assert not {"token_hash", "bankid_session_id", "poll_lease_until"} & inserted.keys()
    assert has(inserted, id=str(signer_id), status="pending")

    await update("poll_lease_until = now() + interval '10 seconds'")
    await update("token_hash = :t", t=sha(f"token-{uuid4()}"))
    assert len(await audit()) == 1

    await update("last_error_code = 'SIGNING_NAME_MISMATCH'")
    _, (old, new) = await audit()
    assert has(new, last_error_code="SIGNING_NAME_MISMATCH")
    assert old is not None and "token_hash" not in old
