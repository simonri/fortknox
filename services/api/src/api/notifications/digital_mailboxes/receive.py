"""Reading a company's Kivra or Billo mailbox into the Inkorg (port of src/lib/digital-mailboxes/receive.ts).

One loop for both providers: list what the mailbox received since the connection's receive_since, skip what an arrival already records,
and file the rest the way the v1 partner door does (api.documents.partner_delivery): through the invoice inbox's pipeline (content
dedupe, extraction, Arkiv), nothing booked, every document waiting in the Inkorg for a person or a granted agent. Each document is an
arrival under source 'kivra' or 'billo' with the provider's id as source_ref, which is the idempotency key: a webhook and the cron sweep
that both see a document file it once.

The first filable part (PDF or image) is the inbox item; further parts (a specification, terms) are archived as underlag beside it and
linked to the same arrival. A content with no file part (a plain-text letter) is recorded as an arrival with nothing filed, so it is not
fetched again.

The pipeline is reached through the integrations registry's services, never imported."""

from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.dates import js_date_parse
from api.bookkeeping.document_service import upload_document
from api.common.js_error import error_message
from api.documents.arrivals import ArrivalActor, link_arrival_outputs, record_arrival, record_document_arrival, sanitise_arrival_json
from api.documents.partner_delivery import INVOICE_INBOX_EXTENSION_ID, FileInboxDelivery, InboxDeliveryKind
from api.documents.upload_types import INBOX_UPLOAD_TYPES
from api.integrations.registry import extension_registry
from api.notifications.digital_mailboxes.connections import Connection, connection_error, update_connection
from api.notifications.digital_mailboxes.http import DigitalMailboxApiError
from api.notifications.digital_mailboxes.logs import CallerLog, log_info, log_warning
from api.notifications.digital_mailboxes.types import MailboxReceiver

# Documents filed per connection per run; the rest wait for the next run.
MAX_DOCUMENTS_PER_RUN = 25

type DeliveryOutcome = Literal["filed", "already", "no_file"]

_KIND_HINTS: dict[str, InboxDeliveryKind] = {"invoice": "supplier_invoice", "receipt": "receipt"}


class InboxUnavailableError(Exception):
  """The invoice inbox is not enabled in this deployment."""


def receive_account_of(connection: Connection) -> dict[str, str | None] | None:
  return {"accountRef": connection["account_ref"], "mailboxRef": connection["mailbox_ref"]} if connection["account_ref"] else None


async def _arrival_exists(session: AsyncSession, company_id: str, source: str, ref: str) -> bool:
  sql = text("SELECT 1 FROM arrivals WHERE company_id = :c AND source = :s AND source_ref = :r")
  return (await session.execute(sql, {"c": UUID(company_id), "s": source, "r": ref})).first() is not None


async def resolve_inbox_owner(session: AsyncSession, connection: Connection) -> str | None:
  """Whom the filed documents belong to: the member who connected the mailbox while still a member, else the company's first owner (the
  Peppol door's rule). None when the company has neither."""
  connected_by = connection["receive_connected_by"]
  sql = text(
    """
    SELECT user_id FROM company_members
    WHERE company_id = :c AND (user_id = :connected_by OR role = 'owner')
    ORDER BY (user_id = :connected_by) DESC NULLS LAST, created_at ASC
    LIMIT 1
    """
  )
  owner = await session.scalar(sql, {"c": UUID(connection["company_id"]), "connected_by": UUID(connected_by) if connected_by else None})
  return str(owner) if owner else None


def _file_inbox_delivery() -> FileInboxDelivery:
  extension = extension_registry.get(INVOICE_INBOX_EXTENSION_ID)
  service: FileInboxDelivery | None = (extension.services or {}).get("file_inbox_delivery") if extension else None
  if service is None:
    raise InboxUnavailableError("the invoice-inbox extension is not enabled in this deployment")
  return service


async def deliver_mailbox_document(
  session: AsyncSession, *, connection: Connection, receiver: MailboxReceiver, ref: str, owner_id: str, actor: ArrivalActor, log: CallerLog
) -> DeliveryOutcome:
  """File one mailbox document into the company's Inkorg. Idempotent: a document an arrival already records answers 'already' without a
  call to the provider. A failure leaves nothing of the document in the database, and the session usable."""
  company_id, source = connection["company_id"], connection["provider"]
  account = receive_account_of(connection)
  if not account:
    raise RuntimeError("the connection has no provider account yet")

  if await _arrival_exists(session, company_id, source, ref):
    return "already"

  received = await receiver.get_document(account, ref)
  async with session.begin_nested():
    return await _file_document(session, company_id, source, ref, owner_id, actor, received["document"], received["files"], log)


async def _file_document(
  session: AsyncSession,
  company_id: str,
  source: Any,
  ref: str,
  owner_id: str,
  actor: ArrivalActor,
  document: dict[str, Any],
  files: list[dict[str, Any]],
  log: CallerLog,
) -> DeliveryOutcome:
  filable = [file for file in files if file["contentType"] in INBOX_UPLOAD_TYPES and file["bytes"]]
  sender = {key: value for key, value in (("name", document["senderName"]), ("org_number", document["senderOrgNumber"])) if value}
  source_meta = {"kind": document["kind"], "provider_meta": sanitise_arrival_json(document["meta"])}
  received_at = document["receivedAt"] if document["receivedAt"] is not None else datetime.now(UTC)

  if not filable:
    await record_arrival(
      session,
      {
        "company_id": company_id,
        "source": source,
        "source_ref": ref,
        "received_at": received_at,
        "sender": sender,
        "subject": document["subject"],
        "fetched_by": actor,
        "source_meta": {**source_meta, "skipped": "no_file_part"},
      },
    )
    log_info(log, "mailbox document has no file to file", companyId=company_id, provider=source, ref=ref)
    return "no_file"

  main, *rest = filable
  delivered = await _file_inbox_delivery()(
    session,
    {
      "user_id": owner_id,
      "company_id": company_id,
      "file": {"name": main["name"], "buffer": main["bytes"], "type": main["contentType"]},
      "kind_hint": _KIND_HINTS.get(document["kind"]),
      "sender_name": document["senderName"],
      "subject": document["subject"],
      "received_at": document["receivedAt"],
      "channel_context": {"intake_source": source, "external_ref": ref},
    },
  )
  recorded = await record_document_arrival(
    session,
    company_id=company_id,
    source=source,
    document_id=delivered["document_id"],
    inbox_item_id=delivered["inbox_item_id"],
    source_ref=ref,
    fetched_by=actor,
    sender=sender,
    subject=document["subject"],
    received_at=received_at,
    source_meta=source_meta,
  )

  # The other parts are underlag of the same delivery: archived (deduped on content) and linked to the arrival, never filed as items of
  # their own.
  for part in rest:
    try:
      async with session.begin_nested():
        archived = await upload_document(
          session,
          owner_id,
          company_id,
          {"name": part["name"], "buffer": part["bytes"], "type": part["contentType"]},
          {"upload_source": "api", "dedupeByContent": True},
        )
        if recorded:
          await link_arrival_outputs(session, recorded["arrival"], [{"kind": "document", "id": str(archived["id"]), "role": "attachment"}])
    except Exception as err:
      log_warning(log, "mailbox document part could not be archived", companyId=company_id, provider=source, ref=ref, reason=error_message(err))
  return "filed"


async def sync_connection(
  session: AsyncSession, *, connection: Connection, receiver: MailboxReceiver, actor: ArrivalActor, log: CallerLog, max_documents: int = MAX_DOCUMENTS_PER_RUN
) -> dict[str, Any]:
  """Read one connection's mailbox: `{filed, already, noFile, failed, more}`, `more` when more documents wait than one run files. A
  provider or storage failure on one document is logged and counted, and the run goes on; a failure to list is recorded on the
  connection (last_error) and raised."""
  result: dict[str, Any] = {"filed": 0, "already": 0, "noFile": 0, "failed": 0, "more": False}
  company_id, provider = connection["company_id"], connection["provider"]
  account = receive_account_of(connection)
  if not account or connection["receive_state"] != "active":
    return result

  owner_id = await resolve_inbox_owner(session, connection)
  if not owner_id:
    await update_connection(session, connection, connection_error("Företaget saknar ägare att lägga dokumenten hos."))
    return result

  since = connection["receive_since"]
  try:
    listed = await receiver.list_documents(account, datetime.fromisoformat(since) if since else None)
  except Exception as err:
    await update_connection(session, connection, connection_error(error_message(err)))
    raise

  attempted = 0
  last_error: str | None = None
  # Oldest first, so an interrupted run leaves the newest for the next one in the order they arrived.
  for item in sorted(listed, key=lambda item: js_date_parse(item["receivedAt"] or "") or 0):
    ref = item["ref"]
    if await _arrival_exists(session, company_id, provider, ref):
      result["already"] += 1
      continue
    if attempted >= max_documents:
      result["more"] = True
      break
    attempted += 1
    try:
      outcome = await deliver_mailbox_document(session, connection=connection, receiver=receiver, ref=ref, owner_id=owner_id, actor=actor, log=log)
      result["noFile" if outcome == "no_file" else outcome] += 1
    except InboxUnavailableError:
      raise
    except Exception as err:
      result["failed"] += 1
      last_error = error_message(err)
      provider_kind = err.kind if isinstance(err, DigitalMailboxApiError) else None
      log_warning(log, "mailbox document could not be filed", companyId=company_id, provider=provider, ref=ref, reason=last_error, providerKind=provider_kind)

  outcome_patch = connection_error(last_error) if last_error is not None else {"last_error": None, "last_error_at": None}
  await update_connection(session, connection, {"last_synced_at": datetime.now(UTC), **outcome_patch})
  return result
