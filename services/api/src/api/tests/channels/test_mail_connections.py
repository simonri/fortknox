"""Port of src/extensions/general/mail/lib/__tests__/connect-audit.test.ts, disconnect-audit.test.ts, scope-missing.test.ts and
token-reseal.test.ts, against mail_connections and audit_log in Postgres."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.auth.google_revoke import GoogleRevocationResult
from api.common.aes_gcm import seal_aes_gcm, sha256_key
from api.documents.repository import Fetched
from api.mail import connections, connections_repository
from api.mail.connections import (
  MailConnectionRow,
  disconnect,
  find_connection_owner,
  get_access_token,
  list_active_connections,
  list_connection_ids,
  list_connections,
  list_grants_connected_by,
  save_connection,
  touch_searched,
)
from api.mail.token_crypto import b64url_encode, decrypt_token, encrypt_token
from api.settings import settings
from api.tests.banking.enable_banking_harness import RecordingLog
from api.tests.channels.conftest import GMAIL_SCOPE, connection_rows, insert_connection, mail_audits
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user
from api.tests.import_export.backup_wire import Wire, answer
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ORIGIN = "https://app.example"
SECRET = "service-role-secret"
SIGN_IN_ONLY = ["openid", "https://www.googleapis.com/auth/userinfo.email"]


@dataclass(frozen=True)
class Books:
  session: AsyncSession
  company: UUID
  user: UUID


@pytest_asyncio.fixture
async def books(session: AsyncSession, mail_settings: pytest.MonkeyPatch) -> Books:
  mail_settings.setattr(settings, "CREDENTIALS_ENCRYPTION_KEY", SECRET)
  user = await insert_user(session)
  company = await insert_company(session, user)
  await insert_company_member(session, company, user, "owner")
  return Books(session, company, user)


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> RecordingLog:
  recorder = RecordingLog()
  monkeypatch.setattr(connections, "log", recorder)
  return recorder


def failing(monkeypatch: pytest.MonkeyPatch, query: str, message: str) -> None:
  async def refuse(*_: Any, **__: Any) -> Fetched:
    return Fetched(rows=[], error={"code": "XX000", "message": message})

  monkeypatch.setattr(connections_repository, query, refuse)


async def save(books: Books, **over: Any) -> None:
  values: dict[str, Any] = {
    "company_id": books.company,
    "user_id": books.user,
    "provider": "gmail",
    "email_address": "  Ekonomi@Nordvik.se ",
    "refresh_token": "refresh-plain",
    "access_token": "access-plain",
    "expires_at": datetime(2030, 1, 1, tzinfo=UTC),
    "scopes": [GMAIL_SCOPE],
    **over,
  }
  await save_connection(books.session, **values)


class TestSaveConnection:
  async def test_audits_who_connected_which_mailbox_with_the_scopes_google_granted(self, books: Books) -> None:
    await save(books)
    [row] = await connection_rows(books.session, books.company)
    [audit] = await mail_audits(books.session, books.company)
    assert (audit["user_id"], audit["action"], audit["record_id"]) == (books.user, "INSERT", row["id"])
    assert audit["old_state"] is None
    assert audit["new_state"] == {"email_address": "ekonomi@nordvik.se", "provider": "gmail", "scopes": [GMAIL_SCOPE]}
    assert audit["description"] == "Brevlåda ansluten: ekonomi@nordvik.se (gmail)"

  async def test_reconnecting_a_parked_mailbox_refreshes_the_grant_instead_of_adding_a_twin(self, books: Books) -> None:
    first = await insert_connection(books.session, books.company, None, status="needs_reconsent", last_error_code="invalid_grant", scopes=SIGN_IN_ONLY)
    await save(books)
    [row] = await connection_rows(books.session, books.company)
    assert (row["id"], row["status"], row["last_error_code"], row["connected_by"]) == (first, "active", None, books.user)
    assert row["scopes"] == [GMAIL_SCOPE]

  async def test_never_copies_a_token_into_the_audit_trail_plain_or_encrypted(self, books: Books) -> None:
    await save(books)
    [row] = await connection_rows(books.session, books.company)
    blob = json.dumps((await mail_audits(books.session, books.company))[0], default=str)
    for secret in ("refresh-plain", "access-plain", row["encrypted_refresh_token"], row["encrypted_access_token"], "encrypted_"):
      assert secret not in blob
    # And the row itself stores ciphertext, never the plain token.
    assert decrypt_token(row["encrypted_refresh_token"]) == "refresh-plain"
    assert "refresh-plain" not in row["encrypted_refresh_token"]

  async def test_writes_no_audit_entry_for_a_grant_that_could_not_be_saved(self, books: Books) -> None:
    with pytest.raises(RuntimeError, match=r"Failed to save mail connection: .*mail_connections_provider_check"):
      await save(books, provider="yahoo")
    assert await mail_audits(books.session, books.company) == []

  async def test_keeps_the_saved_grant_when_only_the_audit_entry_fails(self, books: Books, log: RecordingLog, monkeypatch: pytest.MonkeyPatch) -> None:
    failing(monkeypatch, "insert_audit", "audit down")
    await save(books)
    assert len(await connection_rows(books.session, books.company)) == 1
    assert [message for message, _ in log.calls["error"]] == ["mailbox connected but the audit entry failed to write"]


class Google:
  """revokeGoogleToken, faked: its answer, the tokens it got, and whether the row was still there at the time."""

  def __init__(self, books: Books) -> None:
    self.books = books
    self.result = GoogleRevocationResult("revoked", 200, None)
    self.tokens: list[str] = []
    self.rows_left: list[int] = []

  async def __call__(self, token: str) -> GoogleRevocationResult:
    self.tokens.append(token)
    self.rows_left.append(len(await connection_rows(self.books.session, self.books.company)))
    return self.result


@pytest.fixture
def google(books: Books, monkeypatch: pytest.MonkeyPatch) -> Google:
  fake = Google(books)
  monkeypatch.setattr(connections, "revoke_google_token", fake)
  return fake


class TestDisconnect:
  async def _disconnected(self, books: Books, **over: Any) -> dict[str, Any]:
    connection = await insert_connection(books.session, books.company, books.user, **{"encrypted_refresh_token": encrypt_token("refresh-token-1"), **over})
    await disconnect(books.session, books.company, connection, books.user)
    assert await connection_rows(books.session, books.company) == []
    [audit] = await mail_audits(books.session, books.company)
    assert audit["record_id"] == connection
    return audit

  async def test_records_who_disconnected_which_mailbox_and_when(self, books: Books, google: Google) -> None:
    audit = await self._disconnected(books)
    assert (audit["user_id"], audit["action"], audit["table_name"]) == (books.user, "DELETE", "mail_connections")
    assert audit["description"] == "Brevlåda frånkopplad: ekonomi@nordvik.se (gmail)"
    assert audit["old_state"] == {"email_address": "ekonomi@nordvik.se", "provider": "gmail"}

  async def test_revokes_the_grant_at_google_before_the_row_goes_and_records_that_google_confirmed_it(self, books: Books, google: Google) -> None:
    audit = await self._disconnected(books)
    # The token only exists while the row does.
    assert (google.tokens, google.rows_left) == (["refresh-token-1"], [1])
    assert audit["new_state"] == {"provider_revocation": "revoked"}

  @pytest.mark.parametrize("result", [GoogleRevocationResult("failed", None, "TimeoutError"), GoogleRevocationResult("already_invalid", 400, "invalid_token")])
  async def test_still_disconnects_when_google_does_not_confirm_and_records_its_answer(
    self, books: Books, google: Google, result: GoogleRevocationResult
  ) -> None:
    google.result = result
    assert (await self._disconnected(books))["new_state"] == {"provider_revocation": result.outcome}

  async def test_leaves_the_google_grant_alone_while_another_company_still_reads_the_same_mailbox(self, books: Books, google: Google) -> None:
    other = await insert_company(books.session, books.user, name="Annat AB")
    await insert_connection(books.session, other, books.user)
    audit = await self._disconnected(books)
    assert google.tokens == []
    assert audit["new_state"] == {"provider_revocation": "shared"}
    assert len(await connection_rows(books.session, other)) == 1

  async def test_another_companys_parked_grant_does_not_count_as_shared(self, books: Books, google: Google) -> None:
    other = await insert_company(books.session, books.user, name="Annat AB")
    await insert_connection(books.session, other, books.user, status="needs_reconsent")
    assert (await self._disconnected(books))["new_state"] == {"provider_revocation": "revoked"}

  async def test_does_not_revoke_on_a_guess_when_it_cannot_tell_whether_the_grant_is_shared(
    self, books: Books, google: Google, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    failing(monkeypatch, "count_other_readers", "statement timeout")
    assert (await self._disconnected(books))["new_state"] == {"provider_revocation": "failed"}
    assert google.tokens == []

  async def test_asks_google_nothing_when_there_is_no_token_left_to_revoke_with(self, books: Books, google: Google) -> None:
    assert (await self._disconnected(books, encrypted_refresh_token=""))["new_state"] == {"provider_revocation": "no_token"}
    assert google.tokens == []

  async def test_never_copies_the_credential_into_the_audit_trail(self, books: Books, google: Google) -> None:
    stored = encrypt_token("refresh-token-1")
    blob = json.dumps(await self._disconnected(books, encrypted_refresh_token=stored), default=str)
    for secret in (stored, "refresh-token-1", "encrypted_refresh_token"):
      assert secret not in blob

  async def test_does_not_claim_a_disconnect_that_the_database_refused(self, books: Books, google: Google, monkeypatch: pytest.MonkeyPatch) -> None:
    connection = await insert_connection(books.session, books.company, books.user, encrypted_refresh_token=encrypt_token("refresh-token-1"))
    failing(monkeypatch, "delete", "permission denied")
    with pytest.raises(RuntimeError, match="permission denied"):
      await disconnect(books.session, books.company, connection, books.user)
    assert await mail_audits(books.session, books.company) == []

  async def test_writes_nothing_and_asks_google_nothing_when_there_was_no_such_connection(self, books: Books, google: Google) -> None:
    other = await insert_company(books.session, books.user, name="Annat AB")
    elsewhere = await insert_connection(books.session, other, books.user)
    for connection in (uuid4(), elsewhere):
      await disconnect(books.session, books.company, connection, books.user)
    assert await mail_audits(books.session, books.company) == []
    assert google.tokens == []
    assert len(await connection_rows(books.session, other)) == 1


class TestListConnections:
  async def _only(self, books: Books, **over: Any) -> dict[str, Any]:
    await insert_connection(books.session, books.company, books.user, **over)
    [row] = await list_connections(books.session, books.company)
    return row

  async def test_shows_a_grant_without_the_gmail_scope_as_needing_a_reconnect_and_writes_nothing(self, books: Books) -> None:
    row = await self._only(books, scopes=SIGN_IN_ONLY)
    assert (row["status"], row["lastErrorCode"]) == ("needs_reconsent", "scope_missing")
    [stored] = await connection_rows(books.session, books.company)
    assert (stored["status"], stored["last_error_code"]) == ("active", None)

  # The reviewer's demo row, an older grant next to the sign-in scopes, and scopes Google did not state (RFC 6749 5.1).
  @pytest.mark.parametrize("scopes", [[GMAIL_SCOPE], ["openid", GMAIL_SCOPE, SIGN_IN_ONLY[1]], []])
  async def test_keeps_a_grant_that_can_read_gmail_active(self, books: Books, scopes: list[str]) -> None:
    row = await self._only(books, scopes=scopes)
    assert (row["status"], row["lastErrorCode"]) == ("active", None)

  async def test_reports_a_row_that_is_already_parked_exactly_as_it_is_stored(self, books: Books) -> None:
    row = await self._only(books, status="needs_reconsent", last_error_code="invalid_grant")
    assert (row["status"], row["lastErrorCode"]) == ("needs_reconsent", "invalid_grant")

  async def test_leaves_providers_other_than_gmail_out_of_the_gmail_scope_rule(self, books: Books) -> None:
    assert (await self._only(books, scopes=["Mail.Read"], provider="microsoft"))["status"] == "active"

  async def test_never_answers_with_a_token_or_the_scope_list(self, books: Books) -> None:
    row = await self._only(books, scopes=SIGN_IN_ONLY)
    assert set(row) == {"id", "provider", "emailAddress", "scopeLabel", "status", "lastSearchedAt", "lastErrorCode"}


class TestListActiveConnections:
  async def test_parks_a_grant_without_the_gmail_scope_as_needs_reconsent_and_leaves_it_out(self, books: Books) -> None:
    await insert_connection(books.session, books.company, books.user, email_address="c1@example.se", scopes=SIGN_IN_ONLY)
    demo = await insert_connection(books.session, books.company, books.user, email_address="demo@example.se")
    assert [c.id for c in await list_active_connections(books.session, books.company)] == [demo]
    parked, kept = await connection_rows(books.session, books.company)
    assert (parked["status"], parked["last_error_code"]) == ("needs_reconsent", "scope_missing")
    assert parked["last_error_at"] is not None
    assert kept["status"] == "active"

  async def test_only_parks_the_row_as_it_was_read_so_a_reconnect_in_between_wins(self, books: Books) -> None:
    connection = await insert_connection(books.session, books.company, books.user, scopes=SIGN_IN_ONLY)
    stale = datetime(2026, 9, 1, 10, tzinfo=UTC)
    await connections_repository.park(books.session, connection, "scope_missing", datetime.now(UTC), stale)
    assert (await connection_rows(books.session, books.company))[0]["status"] == "active"

  async def test_writes_nothing_when_every_grant_can_read_gmail(self, books: Books) -> None:
    await insert_connection(books.session, books.company, books.user, email_address="demo@example.se")
    await insert_connection(books.session, books.company, books.user, email_address="unstated@example.se", scopes=[])
    before = await connection_rows(books.session, books.company)
    assert len(await list_active_connections(books.session, books.company)) == 2
    assert await connection_rows(books.session, books.company) == before


def legacy_seal(plaintext: str) -> str:
  return b64url_encode(seal_aes_gcm(sha256_key("mail-connections:v1:" + SECRET), plaintext))


class TestGetAccessToken:
  async def _connection(self, books: Books, refresh_token: str, **over: Any) -> MailConnectionRow:
    await insert_connection(books.session, books.company, books.user, encrypted_refresh_token=refresh_token, **over)
    [connection] = await list_active_connections(books.session, books.company)
    return connection

  async def _stored(self, books: Books) -> dict[str, Any]:
    [row] = await connection_rows(books.session, books.company)
    return row

  async def test_writes_a_legacy_refresh_token_back_under_the_dedicated_key(self, books: Books, wire: Wire) -> None:
    connection = await self._connection(books, legacy_seal("refresh-prod"))
    wire.answers(answer({"access_token": "access-new", "expires_in": 3600}))
    assert await get_access_token(books.session, connection, ORIGIN) == "access-new"
    assert wire.form(0)["refresh_token"] == "refresh-prod"
    row = await self._stored(books)
    assert row["encrypted_refresh_token"].startswith("v2.")
    assert decrypt_token(row["encrypted_refresh_token"]) == "refresh-prod"
    assert decrypt_token(row["encrypted_access_token"]) == "access-new"

  async def test_a_reconnect_since_the_read_wins_over_the_reseal(self, books: Books) -> None:
    connection = await self._connection(books, legacy_seal("refresh-prod"))
    await connections_repository.replace_refresh_token(books.session, connection.id, "another ciphertext", "v2.resealed")
    assert (await self._stored(books))["encrypted_refresh_token"] == connection.encrypted_refresh_token

  async def test_reseals_only_once_a_v2_refresh_token_is_left_as_it_is(self, books: Books, wire: Wire) -> None:
    sealed = encrypt_token("refresh-v2")
    connection = await self._connection(books, sealed)
    wire.answers(answer({"access_token": "access-new"}))
    assert await get_access_token(books.session, connection, ORIGIN) == "access-new"
    assert (await self._stored(books))["encrypted_refresh_token"] == sealed

  async def test_leaves_legacy_tokens_alone_when_there_is_no_dedicated_key_to_seal_with(
    self, books: Books, wire: Wire, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "MAIL_TOKEN_ENCRYPTION_KEY", "")
    legacy = legacy_seal("refresh-prod")
    connection = await self._connection(books, legacy)
    wire.answers(answer({"access_token": "access-new"}))
    assert await get_access_token(books.session, connection, ORIGIN) == "access-new"
    assert (await self._stored(books))["encrypted_refresh_token"] == legacy

  async def test_does_not_reseal_when_the_refresh_failed(self, books: Books, wire: Wire) -> None:
    legacy = legacy_seal("refresh-prod")
    connection = await self._connection(books, legacy)
    wire.answers(OSError("network"))
    assert await get_access_token(books.session, connection, ORIGIN) is None
    row = await self._stored(books)
    assert (row["encrypted_refresh_token"], row["status"]) == (legacy, "active")

  async def test_fails_closed_on_a_v2_grant_once_the_dedicated_key_is_gone_without_parking_it(
    self, books: Books, wire: Wire, log: RecordingLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    connection = await self._connection(books, encrypt_token("refresh-v2"))
    before = await self._stored(books)
    monkeypatch.setattr(settings, "MAIL_TOKEN_ENCRYPTION_KEY", "")
    assert await get_access_token(books.session, connection, ORIGIN) is None
    assert wire.requests == []
    # A missing key is a configuration error: restoring it must bring the mailbox back, so nothing is written.
    assert await self._stored(books) == before
    assert len(log.calls["error"]) == 1

  async def test_a_token_that_still_lives_is_used_as_it_is(self, books: Books, wire: Wire) -> None:
    connection = await self._connection(
      books, encrypt_token("r"), encrypted_access_token=encrypt_token("access-1"), access_token_expires_at=datetime(2099, 1, 1, tzinfo=UTC)
    )
    assert await get_access_token(books.session, connection, ORIGIN) == "access-1"
    assert wire.requests == []

  async def test_a_grant_google_has_revoked_is_parked(self, books: Books, wire: Wire) -> None:
    connection = await self._connection(books, encrypt_token("r"))
    wire.answers(answer({"error": "invalid_grant"}, 400))
    assert await get_access_token(books.session, connection, ORIGIN) is None
    row = await self._stored(books)
    assert (row["status"], row["last_error_code"]) == ("needs_reconsent", "invalid_grant")


async def test_the_reads_the_search_service_and_the_erasure_use(books: Books) -> None:
  other = await insert_company(books.session, books.user, name="Annat AB")
  mine = await insert_connection(books.session, books.company, books.user)
  elsewhere = await insert_connection(books.session, other, books.user, email_address="a@example.se")
  await insert_connection(books.session, other, books.user, email_address="b@example.se", encrypted_refresh_token="")
  orphan = await insert_connection(books.session, books.company, None, email_address="c@example.se")

  assert {grant.id for grant in await list_grants_connected_by(books.session, books.user)} == {mine, elsewhere}
  assert set(await list_connection_ids(books.session, books.company)) == {mine, orphan}
  owner = await find_connection_owner(books.session, books.company, orphan)
  assert owner is not None
  assert owner.connected_by is None
  assert await find_connection_owner(books.session, books.company, elsewhere) is None
  await touch_searched(books.session, mine)
  assert [row["last_searched_at"] is not None for row in await connection_rows(books.session, books.company)] == [False, True]
