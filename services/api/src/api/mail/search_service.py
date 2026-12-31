"""The Gmail implementation of the mail-search contract (port of src/extensions/general/mail/lib/search-service.ts).

Query-then-classify, never sync: each purchase runs a provider-side search, metadata is pulled for the few hits, and the caller
decides. No mailbox is mirrored, no message body is stored, and nothing is written back to the mailbox. That keeps this inside
Google's Limited Use terms and GDPR data minimisation, and it is the promise the consent screen makes.
"""

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Final
from uuid import UUID

from api.common.js_error import error_message
from api.common.logger import create_logger
from api.common.own_session import own_session
from api.mail import connections, connections_repository, gmail_client
from api.mail.connections import MailConnectionRow
from api.mail.gmail_query import build_gmail_query, looks_like_receipt
from api.mail.google_oauth import is_google_mail_configured
from api.mail.types import FetchedAttachment, MailCandidate, MailSearchQuery, PreparedGrantRevocation
from api.settings import settings

log = create_logger("mail-search")

# Message summaries pulled at once, per connection. Gmail enforces a per-user concurrency ceiling, not just a daily quota, and
# answers 429 "Too many concurrent requests for user" well below any volume this app generates: fanning out over every id at
# once reliably tripped it and the whole search came back empty.
GMAIL_SUMMARY_CONCURRENCY: Final = 5


def _canonical_origin() -> str:
  """The origin the redirect_uri is rebuilt from during a token refresh: Google requires the value the grant was issued against,
  so it is the deployment's, not a request's (the hunt also runs from a cron)."""
  return settings.FRONTEND_BASE_URL.strip() or "http://localhost:3000"


async def _map_with_concurrency[T, R](items: Sequence[T], limit: int, fn: Callable[[T], Awaitable[R]]) -> list[R]:
  """Map with at most `limit` calls in flight, in input order. The first failure cancels the rest."""
  slots = asyncio.Semaphore(limit)

  async def run(item: T) -> R:
    async with slots:
      return await fn(item)

  async with asyncio.TaskGroup() as group:
    tasks = [group.create_task(run(item)) for item in items]
  return [task.result() for task in tasks]


class GmailSearchService:
  def __init__(self) -> None:
    # Connections whose search failed during the last search() call. A refused mailbox returns no candidates, exactly like an
    # empty one, so without this the run reports "nothing found" about a mailbox it never managed to read.
    self._failures = 0

  def is_configured(self) -> bool:
    return is_google_mail_configured()

  def release_cache(self) -> None:
    """Messages are cached so one mail is not downloaded once per purchase, and a cached message carries its body. The hunt calls
    this when it is done, so a body never outlives the run that read it."""
    gmail_client.clear_message_cache()

  def search_failure_count(self) -> int:
    """How many connections refused the last search."""
    return self._failures

  async def search(self, company_id: str, query: MailSearchQuery) -> list[MailCandidate]:
    if not self.is_configured():
      return []
    self._failures = 0
    async with own_session() as session:
      usable = await connections.list_active_connections(session, company_id)
    if not usable:
      return []

    q = build_gmail_query(query)
    # Mailboxes are searched in parallel: one slow account should not delay the rest. The fan-out per message is throttled.
    per_connection = await asyncio.gather(*(self._search_one(connection, q, query.get("limit")) for connection in usable))
    return [candidate for candidates in per_connection for candidate in candidates]

  async def _search_one(self, connection: MailConnectionRow, q: str, limit: int | None) -> list[MailCandidate]:
    # A dead grant shrinks the hunt rather than aborting it (get_access_token has parked it as needs_reconsent). It still counts
    # as a mailbox this run could not read, as does a token endpoint that timed out or a grant whose encryption key is missing:
    # none may be reported as "nothing there".
    async with own_session() as session:
      access_token = await connections.get_access_token(session, connection, _canonical_origin())
    if not access_token:
      self._failures += 1
      return []

    try:
      ids = await gmail_client.search_message_ids(access_token, q, **({} if limit is None else {"max_results": limit}))
      if not ids:
        return []
      summaries = await _map_with_concurrency(
        ids,
        GMAIL_SUMMARY_CONCURRENCY,
        lambda message_id: gmail_client.get_message_summary(access_token, message_id, str(connection.id), connection.email_address),
      )
      async with own_session() as session:
        await connections.touch_searched(session, connection.id)
      # Cheap pre-filter before anything expensive looks at these.
      return [c for c in summaries if looks_like_receipt(c["subject"], c["from"])]
    except Exception as error:
      # One mailbox's failure is never the company's: the others still have answers. But a refused search is not an empty one,
      # and the caller has to be able to tell them apart.
      self._failures += 1
      cause = error.exceptions[0] if isinstance(error, ExceptionGroup) else error
      log.warn("gmail search failed for connection", {"connectionId": str(connection.id), "error": error_message(cause)})
      return []

  async def end_company_grants(self, company_id: UUID, user_id: UUID) -> dict[str, int]:
    async with own_session() as session:
      ids = await connections.list_connection_ids(session, company_id)
    failed = 0
    for connection_id in ids:
      try:
        async with own_session() as session:
          await connections.disconnect(session, company_id, connection_id, user_id)
      except Exception:
        failed += 1
    if failed > 0:
      log.warn("some mailbox grants were not ended on company archive", {"companyId": str(company_id), "failed": failed})
    return {"ended": len(ids) - failed, "failed": failed}

  async def prepare_grant_revocation(self, user_id: UUID) -> PreparedGrantRevocation | None:
    async with own_session() as session:
      grants = await connections.list_grants_connected_by(session, user_id)
    if not grants:
      return None

    async def revoke() -> None:
      # After the erasure the captured rows are revoked and renamed, so the shared-grant check in revoke_stored_grant only sees
      # other people's live connections to the same mailbox, and spares them.
      outcomes: Counter[str] = Counter()
      for grant in grants:
        try:
          async with own_session() as session:
            outcomes[await connections.revoke_stored_grant(session, grant)] += 1
        except Exception:
          outcomes["failed"] += 1
      # Counts only: the person was just erased, so no address is logged.
      tally: dict[str, Any] = {"grants": len(grants), **outcomes}
      log.info("revoked the mailbox grants of an erased account", tally)

    return PreparedGrantRevocation(count=len(grants), revoke=revoke)

  async def fetch_attachment(self, company_id: str, connection_id: str, message_id: str, attachment_id: str) -> FetchedAttachment | None:
    async with own_session() as session:
      # Only a mailbox this company still has, connected and usable.
      row = (await connections_repository.read_active_one(session, company_id, connection_id)).first
      if row is None:
        return None
      access_token = await connections.get_access_token(session, MailConnectionRow(**row), _canonical_origin())
    if not access_token:
      return None

    data, described = await asyncio.gather(
      gmail_client.fetch_attachment_bytes(access_token, message_id, attachment_id),
      gmail_client.describe_attachment(access_token, message_id, attachment_id),
    )
    if data is None:
      return None
    return {
      "filename": described.filename if described else "underlag.pdf",
      "mimeType": described.mime_type if described else "application/octet-stream",
      "bytes": data,
    }


mail_search_service = GmailSearchService()
"""Process-wide: one failure count and one message cache, as the TS's registered instance."""
