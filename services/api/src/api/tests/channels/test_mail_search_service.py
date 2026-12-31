"""Port of src/extensions/general/mail/lib/__tests__/search-concurrency.test.ts, fetch-attachment.test.ts and
erasure-revocation.test.ts: the Gmail search over mail_connections in Postgres and a faked Google, and the seam core reads it
through (api.mail.service)."""

import asyncio
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.auth.google_revoke import GoogleRevocationResult
from api.integrations.registry import extension_registry
from api.mail import connections, gmail_client, search_service, service
from api.mail.search_service import GmailSearchService
from api.mail.token_crypto import b64url_encode, encrypt_token
from api.mail.types import MailSearchQuery
from api.tests.banking.enable_banking_harness import RecordingLog
from api.tests.channels.conftest import connection_rows, insert_connection, mail_audits
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user
from api.tests.import_export.backup_wire import Wire, answer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("own_mail_session", "mail_settings")]

QUERY: MailSearchQuery = {"merchant": "x", "amount": 1, "currency": "SEK", "date": "2026-08-01"}
REFUSED = "Gmail 429: Too many concurrent requests for user."


class Books:
  def __init__(self, session: AsyncSession, user: UUID, company: UUID) -> None:
    self.session, self.user, self.company = session, user, company

  async def connect(self, address: str, company: UUID | None = None, **over: Any) -> UUID:
    token = encrypt_token(f"refresh-{address}")
    return await insert_connection(self.session, company or self.company, self.user, email_address=address, encrypted_refresh_token=token, **over)


@pytest_asyncio.fixture
async def books(session: AsyncSession) -> Books:
  user = await insert_user(session)
  company = await insert_company(session, user)
  await insert_company_member(session, company, user, "owner")
  return Books(session, user, company)


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> RecordingLog:
  recorder = RecordingLog()
  monkeypatch.setattr(search_service, "log", recorder)
  return recorder


class Gmail:
  """The Gmail client, per mailbox: `ids` answers a search (an exception refuses it), `tokens` the access token."""

  def __init__(self) -> None:
    self.ids: dict[str, Any] = {}
    self.tokens: dict[str, str | None] = {}
    self.searched: list[str] = []
    self.limits: list[dict[str, Any]] = []
    self.summaries = 0
    self.in_flight = self.peak = 0
    self.subject: Callable[[str], str] = lambda _: "Kvitto"

  async def access_token(self, _session: Any, connection: Any, _origin: str) -> str | None:
    return self.tokens.get(connection.email_address, connection.email_address)

  async def search(self, token: str, _q: str, **limit: Any) -> list[str]:
    self.searched.append(token)
    self.limits.append(limit)
    ids = self.ids.get(token, [])
    if isinstance(ids, Exception):
      raise ids
    return ids

  async def summary(self, token: str, message_id: str, connection_id: str, mailbox: str) -> dict[str, Any]:
    self.summaries += 1
    self.in_flight += 1
    self.peak = max(self.peak, self.in_flight)
    await asyncio.sleep(0.001)
    self.in_flight -= 1
    return {"messageId": message_id, "connectionId": connection_id, "mailbox": mailbox, "subject": self.subject(message_id), "from": "a@b.c"}


@pytest.fixture
def gmail(monkeypatch: pytest.MonkeyPatch) -> Gmail:
  fake = Gmail()
  monkeypatch.setattr(connections, "get_access_token", fake.access_token)
  monkeypatch.setattr(gmail_client, "search_message_ids", fake.search)
  monkeypatch.setattr(gmail_client, "get_message_summary", fake.summary)
  return fake


class TestSearch:
  async def test_never_has_more_than_a_handful_of_summary_requests_in_flight(self, books: Books, gmail: Gmail) -> None:
    await books.connect("c1")
    gmail.ids["c1"] = [f"m{i}" for i in range(40)]
    found = await GmailSearchService().search(str(books.company), QUERY)
    assert gmail.summaries == 40
    assert 1 < gmail.peak <= 5
    assert [c["messageId"] for c in found] == gmail.ids["c1"]
    [row] = await connection_rows(books.session, books.company)
    assert row["last_searched_at"] is not None

  async def test_reports_a_refused_search_instead_of_passing_it_off_as_an_empty_mailbox(self, books: Books, gmail: Gmail, log: RecordingLog) -> None:
    connection = await books.connect("c1")
    gmail.ids["c1"] = RuntimeError(REFUSED)
    search = GmailSearchService()
    assert await search.search(str(books.company), QUERY) == []
    assert search.search_failure_count() == 1
    assert log.calls["warn"] == [("gmail search failed for connection", {"connectionId": str(connection), "error": REFUSED})]

  async def test_a_refused_summary_fails_that_mailbox_with_gmails_own_words(
    self, books: Books, gmail: Gmail, log: RecordingLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await books.connect("c1")
    gmail.ids["c1"] = ["m1", "m2"]

    async def refuse(*_: Any) -> Any:
      raise RuntimeError(REFUSED)

    monkeypatch.setattr(gmail_client, "get_message_summary", refuse)
    search = GmailSearchService()
    assert await search.search(str(books.company), QUERY) == []
    assert search.search_failure_count() == 1
    assert log.calls["warn"][0][1]["error"] == REFUSED

  async def test_counts_a_genuinely_empty_mailbox_as_no_failure(self, books: Books, gmail: Gmail) -> None:
    await books.connect("c1")
    search = GmailSearchService()
    assert await search.search(str(books.company), QUERY) == []
    assert gmail.searched == ["c1"]
    assert search.search_failure_count() == 0

  async def test_lets_one_refused_mailbox_shrink_the_search_without_hiding_the_others(self, books: Books, gmail: Gmail) -> None:
    await books.connect("c1")
    await books.connect("c2")
    gmail.ids = {"c1": RuntimeError("Gmail 429"), "c2": ["m1"]}
    search = GmailSearchService()
    assert [c["mailbox"] for c in await search.search(str(books.company), QUERY)] == ["c2"]
    assert search.search_failure_count() == 1

  async def test_counts_a_mailbox_it_could_not_get_a_token_for_as_unread_not_as_empty(self, books: Books, gmail: Gmail) -> None:
    await books.connect("c1")
    await books.connect("c2")
    gmail.tokens["c1"] = None
    search = GmailSearchService()
    assert await search.search(str(books.company), QUERY) == []
    assert search.search_failure_count() == 1
    # The mailbox that could be read was still searched.
    assert gmail.searched == ["c2"]

  async def test_starts_each_search_from_zero_failures(self, books: Books, gmail: Gmail) -> None:
    await books.connect("c1")
    gmail.ids["c1"] = RuntimeError("Gmail 429")
    search = GmailSearchService()
    await search.search(str(books.company), QUERY)
    assert search.search_failure_count() == 1
    gmail.ids["c1"] = []
    await search.search(str(books.company), QUERY)
    assert search.search_failure_count() == 0

  async def test_passes_the_limit_on_and_drops_what_is_plainly_no_receipt(self, books: Books, gmail: Gmail) -> None:
    await books.connect("c1")
    gmail.ids["c1"] = ["m1", "m2"]
    gmail.subject = lambda message_id: "Newsletter" if message_id == "m2" else "Kvitto"
    found = await GmailSearchService().search(str(books.company), {**QUERY, "limit": 3})
    assert gmail.limits == [{"max_results": 3}]
    assert [c["messageId"] for c in found] == ["m1"]


class TestFetchAttachment:
  def google_serves_the_file(self, wire: Wire) -> None:
    message = {"payload": {"parts": [{"filename": "kvitto.pdf", "mimeType": "application/pdf", "body": {"attachmentId": "att-1"}}]}}

    def respond(request: httpx.Request) -> httpx.Response:
      wire.requests.append(request)
      if request.url.path == "/token":
        return answer({"access_token": "access-1", "expires_in": 3600})
      return answer({"data": b64url_encode(b"%PDF-1.4")} if "/attachments/" in request.url.path else message)

    wire._answer = respond  # type: ignore[method-assign]
    search_service.gmail_client.fetch_module._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))

  async def test_looks_the_connection_up_within_the_asking_company_and_only_while_it_is_active(self, books: Books, wire: Wire) -> None:
    self.google_serves_the_file(wire)
    connection = await books.connect("c1@example.se")
    ask = GmailSearchService().fetch_attachment
    fetched = await ask(str(books.company), str(connection), "msg-1", "att-1")
    assert fetched == {"filename": "kvitto.pdf", "mimeType": "application/pdf", "bytes": b"%PDF-1.4"}

    asked = len(wire.requests)
    await books.session.execute(text("UPDATE mail_connections SET status = 'needs_reconsent' WHERE id = :id"), {"id": connection})
    assert await ask(str(books.company), str(connection), "msg-1", "att-1") is None
    assert len(wire.requests) == asked

  async def test_downloads_nothing_through_a_connection_the_company_does_not_have(self, books: Books, wire: Wire) -> None:
    connection = await books.connect("c1@example.se")
    other = await insert_company(books.session, books.user)
    assert await GmailSearchService().fetch_attachment(str(other), str(connection), "msg-1", "att-1") is None
    assert await GmailSearchService().fetch_attachment(str(books.company), "not-a-uuid", "msg-1", "att-1") is None
    assert wire.requests == []


@pytest.fixture
def revoked(monkeypatch: pytest.MonkeyPatch) -> list[str]:
  """The tokens Google was asked to revoke."""
  tokens: list[str] = []

  async def revoke(token: str) -> GoogleRevocationResult:
    tokens.append(token)
    return GoogleRevocationResult("revoked", 200, None)

  monkeypatch.setattr(connections, "revoke_google_token", revoke)
  return tokens


class TestPrepareGrantRevocation:
  async def test_prepares_nothing_for_a_person_who_connected_no_mailbox(self, books: Books) -> None:
    assert await GmailSearchService().prepare_grant_revocation(books.user) is None

  async def test_reads_the_grants_up_front_and_revokes_nothing_until_asked(self, books: Books, revoked: list[str], log: RecordingLog) -> None:
    other = await insert_company(books.session, books.user)
    await books.connect("a@example.se")
    await books.connect("b@example.se", other)
    prepared = await GmailSearchService().prepare_grant_revocation(books.user)
    assert prepared is not None and prepared.count == 2
    # A refused erasure drops this value: nothing may have happened yet.
    assert revoked == []

    # What the erasure leaves: no token to revoke with but the ones read above.
    await books.session.execute(text("UPDATE mail_connections SET encrypted_refresh_token = '', status = 'revoked'"))
    await prepared.revoke()
    assert sorted(revoked) == ["refresh-a@example.se", "refresh-b@example.se"]
    assert log.calls["info"] == [("revoked the mailbox grants of an erased account", {"grants": 2, "revoked": 2})]

  async def test_never_raises_out_of_revoke_even_when_one_grant_fails_unexpectedly(
    self, books: Books, log: RecordingLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await books.connect("a@example.se")
    await books.connect("b@example.se")
    asked: list[str] = []

    async def revoke(_session: Any, grant: Any) -> str:
      asked.append(grant.email_address)
      if len(asked) == 1:
        raise RuntimeError("boom")
      return "revoked"

    monkeypatch.setattr(connections, "revoke_stored_grant", revoke)
    prepared = await GmailSearchService().prepare_grant_revocation(books.user)
    assert prepared is not None
    await prepared.revoke()
    assert len(asked) == 2
    assert log.calls["info"][0][1] == {"grants": 2, "failed": 1, "revoked": 1}


class TestEndCompanyGrants:
  async def test_disconnects_every_mailbox_of_the_archived_company_as_the_archiving_user(self, books: Books, revoked: list[str]) -> None:
    await books.connect("c1@example.se")
    await books.connect("c2@example.se", status="needs_reconsent")
    other = await insert_company(books.session, books.user)
    await books.connect("c3@example.se", other)
    assert await GmailSearchService().end_company_grants(books.company, books.user) == {"ended": 2, "failed": 0}
    assert await connection_rows(books.session, books.company) == []
    assert len(await connection_rows(books.session, other)) == 1
    assert {(a["user_id"], a["action"]) for a in await mail_audits(books.session, books.company)} == {(books.user, "DELETE")}
    assert len(revoked) == 2

  async def test_keeps_going_past_a_mailbox_that_fails_and_counts_it(self, books: Books, log: RecordingLog, monkeypatch: pytest.MonkeyPatch) -> None:
    await books.connect("c1@example.se")
    await books.connect("c2@example.se")
    calls = 0

    async def disconnect(*_: Any) -> None:
      nonlocal calls
      calls += 1
      if calls == 1:
        raise RuntimeError("permission denied")

    monkeypatch.setattr(connections, "disconnect", disconnect)
    assert await GmailSearchService().end_company_grants(books.company, books.user) == {"ended": 1, "failed": 1}
    assert calls == 2
    assert log.calls["warn"][0][1] == {"companyId": str(books.company), "failed": 1}

  async def test_does_nothing_for_a_company_without_mailboxes(self, books: Books, revoked: list[str]) -> None:
    assert await GmailSearchService().end_company_grants(books.company, books.user) == {"ended": 0, "failed": 0}
    assert revoked == []


class TestTheSeam:
  """api.mail.service: the registered service, or the no-op when the mail extension is off."""

  @pytest.mark.usefixtures("mail_registered")
  async def test_reads_through_the_service_while_the_extension_is_registered(self, books: Books, gmail: Gmail) -> None:
    await books.connect("c1")
    gmail.ids["c1"] = ["m1"]
    assert service.mail_search_is_configured() is True
    assert len(await service.search_mail(str(books.company), QUERY)) == 1
    gmail.ids["c1"] = RuntimeError("Gmail 429")
    await service.search_mail(str(books.company), QUERY)
    assert service.mail_search_failure_count() == 1
    gmail_client._summary_cache[("c", "m")] = {}  # type: ignore[assignment,typeddict-item]
    service.release_mail_search_cache()
    assert gmail_client._summary_cache == {}

  async def test_answers_like_no_mailbox_without_the_extension(self, books: Books, gmail: Gmail, monkeypatch: pytest.MonkeyPatch) -> None:
    await books.connect("c1")
    monkeypatch.setattr(extension_registry, "get", lambda _: None)
    assert service.mail_search_is_configured() is False
    assert await service.search_mail(str(books.company), QUERY) == []
    assert service.mail_search_failure_count() == 0
    assert await service.fetch_mail_attachment(str(books.company), str(uuid4()), "m", "a") is None
    assert await service.prepare_grant_revocation(books.user) is None
    await service.end_company_grants(books.company, books.user)
    assert len(await connection_rows(books.session, books.company)) == 1
    assert gmail.searched == []
