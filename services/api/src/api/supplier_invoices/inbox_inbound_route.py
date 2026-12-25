"""The invoice inbox's Resend Inbound webhook, POST /extensions/ext/invoice-inbox/inbound (Svix-signed, no user auth;
src/extensions/general/invoice-inbox/index.ts, purchasing.api.02).

Every shared-domain recipient is read (#2181): one mail can name the same inbox under two tags, or two inboxes at
once. Each addressed inbox gets the mail's attachments filed (signature-sized inline images ignored, a body-only mail rendered to
a PDF underlag, as is the body of a mail whose every attachment was refused, a Gmail "forward as attachment" unwrapped),
one InboundMailReceived history record whatever became of it, and the mail itself recorded as an arrival. A young mail over the per-minute cap is handed back to
Resend with a 429 before anything is filed or recorded. The fan-out is capped at five inboxes; the rest are recorded as fan_out_capped, never downloaded.

The TS wrote with a service-role client (the webhook has no user): here the handler uses the request's session with a
system actor, and every statement names the company it acts for. mailparser's simpleParser is mail_parser.parse_eml.
"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import Response

from api.audit.processing_history import AppendEventInput, append_processing_history_with_session
from api.common.db.context import DBContext, set_session_context
from api.common.js_error import error_message
from api.common.js_json import js_stringify, to_js_value
from api.documents import repository
from api.settings import settings
from api.supplier_invoices import resend_inbound
from api.supplier_invoices import upload_and_extract as pipeline
from api.supplier_invoices.email_body_underlag import (
  content_ids_referenced_by_html,
  email_body_to_text,
  is_signature_image,
  is_substantive_body,
  normalise_content_id,
  render_email_body_underlag,
)
from api.supplier_invoices.inbound_arrival import record_inbound_mail_arrivals
from api.supplier_invoices.inbox_common import check_inbox_quota, extension_log, respond, retry_after_header
from api.supplier_invoices.inbox_provisioning import inbox_receives_mail
from api.supplier_invoices.mail_parser import parse_eml

MAX_ATTACHMENTS_PER_EMAIL = 20
# Every addressed inbox costs a full download-and-extract pass: cap the fan-out a sender-controlled list can cause.
MAX_INBOUND_TARGETS_PER_EMAIL = 5
_SYSTEM_ACTOR = {"type": "system", "id": "resend-inbound"}


def _now() -> datetime:
  return datetime.now(UTC)


def _jsonb(value: Any) -> str:
  return js_stringify(to_js_value(value))


async def _history(session: AsyncSession, failure: str, **event: Any) -> None:
  try:
    await append_processing_history_with_session(session, AppendEventInput(aggregate_type="System", actor=_SYSTEM_ACTOR, occurred_at=_now(), **event))
  except Exception as err:
    extension_log.error(failure, {"error": error_message(err)})


def _iso(value: datetime) -> str:
  return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _part_kinds(content_types: list[str | None]) -> tuple[bool, bool]:
  """Whether a mail's parts hold one that is not text/plain, and one that can be a document."""
  non_text = [t for t in content_types if not resend_inbound.is_plain_text_part(t)]
  return bool(non_text), any(not resend_inbound.is_mail_machinery_part(t) for t in non_text)


def _ignored_part(content_type: str | None, has_non_text_part: bool, has_document_part: bool) -> dict[str, str] | None:
  """The reason and type of a part ignored next to the mail's other parts, or None for a part to process."""
  if has_non_text_part and resend_inbound.is_plain_text_part(content_type):
    return {"reason": "text_part", "mime": "text/plain"}
  if has_document_part and resend_inbound.is_mail_machinery_part(content_type):
    return {"reason": "mail_part", "mime": pipeline.sanitise_mime(resend_inbound.base_content_type(content_type))}
  return None


async def inbound(request: Request, _ctx: Any) -> Response:
  domain = settings.MAIL_INBOUND_DOMAIN
  if not domain:
    extension_log.error("[invoice-inbox/inbound] RESEND_INBOUND_DOMAIN not configured")
    return respond({"error": "Inbound not configured"}, 503)

  raw_body = (await request.body()).decode("utf-8", errors="replace")
  try:
    event = resend_inbound.verify_inbound_webhook(raw_body, request.headers)
  except resend_inbound.ResendSignatureError:
    return respond({"error": "Invalid signature"}, 401)
  except Exception as err:
    extension_log.error("[invoice-inbox/inbound] Verification error:", {"error": error_message(err)})
    return respond({"error": "Verification failed"}, 500)

  session: AsyncSession = request.state.async_session
  await set_session_context(session, DBContext(actor_type="system", actor_label="resend-inbound"))

  if not resend_inbound.is_email_received_event(event):
    return respond({"data": {"ignored": event.get("type")}}, 200)

  data = event["data"]
  email_id, to, from_, subject, message_id, created_at = (
    data.get("email_id"),
    data.get("to") or [],
    data.get("from"),
    data.get("subject"),
    data.get("message_id"),
    data.get("created_at"),
  )

  # Recipient -> company resolution.
  targets: list[dict[str, Any]] = []
  shared_inbox_status: str | None = None
  local_part: str | None = None
  for group in resend_inbound.group_shared_recipients_by_inbox(resend_inbound.extract_shared_recipients_for_domain(to, domain)):
    local_part = local_part if local_part is not None else group.local_part
    inbox = (await repository.fetch(session, "SELECT id, company_id, status FROM company_inboxes WHERE local_part = :l", {"l": group.local_part})).first
    if inbox is None:
      continue
    # The active address, or an earlier one a rename kept (crm#1334).
    if not inbox_receives_mail(inbox["status"]):
      shared_inbox_status = shared_inbox_status if shared_inbox_status is not None else inbox["status"]
      continue
    # Two receiving addresses of one company (old and new, or one under two tags) file once.
    if any(t["companyId"] == str(inbox["company_id"]) for t in targets):
      continue
    # The sender-declared kind from the +lev / +ver tag, set only from the addresses that resolved this company.
    kind_hint, conflict = resend_inbound.resolve_kind_hint_for_tags(group.tags)
    known, unknown_count = resend_inbound.split_known_inbox_tags(group.tags)
    targets.append(
      {
        "companyId": str(inbox["company_id"]),
        "inboxId": str(inbox["id"]),
        "tags": known,
        "unknownTagCount": unknown_count,
        "kindHint": kind_hint,
        "tagConflict": conflict,
      }
    )

  deferred_targets = targets[MAX_INBOUND_TARGETS_PER_EMAIL:]
  targets = targets[:MAX_INBOUND_TARGETS_PER_EMAIL]
  if deferred_targets:
    extension_log.warn("[invoice-inbox/inbound] Recipient fan-out capped", {"addressed": len(targets) + len(deferred_targets), "processed": len(targets)})

  if not targets:
    # 410 for a deprecated/blocked shared address, 404 otherwise.
    if shared_inbox_status and shared_inbox_status != "active":
      return respond({"error": "Address no longer active"}, 410)
    extension_log.warn("[invoice-inbox/inbound] No recipient matched", {"to": to, "domain": domain})
    return respond({"error": "Address not found" if local_part else "No matching recipient"}, 404)

  owners: dict[str, str] = {}
  for target in targets:
    company = (await repository.fetch(session, "SELECT created_by FROM companies WHERE id = CAST(:c AS uuid)", {"c": target["companyId"]})).first
    if company is None or not company.get("created_by"):
      extension_log.error("[invoice-inbox/inbound] Company has no created_by", {"companyId": target["companyId"]})
      return respond({"error": "Company owner missing"}, 500)
    owners[target["companyId"]] = str(company["created_by"])

  try:
    full_email = await resend_inbound.fetch_receiving_email(email_id)
  except Exception as err:
    message = error_message(err)
    extension_log.error("[invoice-inbox/inbound] Failed to fetch received email:", {"error": message})
    return respond({"error": f"Fetch failed: {message}"}, 500)

  body_text = full_email.get("text")
  raw_attachments: list[dict[str, Any]] = full_email.get("attachments") or []
  # Per-email attachment cap: a single history event records the drop.
  total_attachments = len(raw_attachments)
  attachments = raw_attachments[:MAX_ATTACHMENTS_PER_EMAIL]
  truncated_count = total_attachments - len(attachments)
  # Signature-sized inline images are never underlag on their own (#2751).
  # Inline means the body shows the image, not what its disposition says: Booking.com marks its logos `attachment` and
  # embeds them by content id, which filed each logo and lost the receipt text. The HTML above has those references
  # rewritten to data: URIs (the form the body document embeds), so they are read from the cid form, fetched only when a
  # small image with a content id is not already inline.
  embedded_ids: set[str] = set()
  if any(a.get("content_id") and not is_signature_image(a) and is_signature_image({**a, "embedded": True}) for a in attachments):
    try:
      embedded_ids = content_ids_referenced_by_html((await resend_inbound.fetch_receiving_email(email_id, html_format="cid")).get("html"))
    except Exception as err:
      # The images are then classified by disposition alone: filed as documents the user can discard, never lost.
      extension_log.warn("[invoice-inbox/inbound] cid-form fetch failed:", {"error": error_message(err)})
  signature_images: list[dict[str, Any]] = []
  document_attachments: list[dict[str, Any]] = []
  for a in attachments:
    signature = is_signature_image({**a, "embedded": normalise_content_id(a.get("content_id")) in embedded_ids})
    (signature_images if signature else document_attachments).append(a)

  body_underlag: dict[str, Any] = {}

  async def render_body_underlag() -> dict[str, Any] | None:
    # The rendering does not depend on the receiving inbox: one mail addressed to several inboxes renders once.
    if "doc" not in body_underlag:
      body_underlag["doc"] = await render_email_body_underlag(
        {
          "from": from_,
          "to": to,
          "subject": subject,
          "receivedAt": created_at,
          "messageId": message_id,
          "html": full_email.get("html"),
          "text": full_email.get("text"),
        },
        # A note next to signature images ("Skickat från min iPhone") is not a receipt.
        require_substantive=bool(signature_images),
      )
    return body_underlag["doc"]

  def email_meta(kind_hint: Any, **over: Any) -> dict[str, Any]:
    return {
      "from": from_,
      "subject": subject,
      "receivedAt": created_at,
      "messageId": message_id,
      "bodyText": body_text,
      "resendEmailId": email_id,
      "kindHint": kind_hint,
      **over,
    }

  # The per-company rate limit, every inbox before any is processed. A refused call takes its increment back, so a
  # redelivery spends no budget.
  limits = {target["companyId"]: await check_inbox_quota(session, target["companyId"]) for target in targets}
  # Over the minute cap, a young mail goes back to Resend (429), whose next attempt lands after the window has turned
  # (crm#1783). The whole mail goes back, for every inbox, so the redelivery files it once each with one record; nothing
  # is recorded for this attempt. Past the redelivery window, and on the day cap, the mail is dropped and recorded.
  redeliver_after = next(
    (limit for limit in limits.values() if not limit.ok and limit.scope == "minute" and resend_inbound.may_redeliver_over_minute_cap(created_at)), None
  )
  if redeliver_after is not None:
    headers = retry_after_header(redeliver_after)
    retry_after = int(headers["Retry-After"])
    extension_log.warn("[invoice-inbox/inbound] Minute cap reached, asking Resend to redeliver", {"targets": len(targets), "retryAfterSec": retry_after})
    return respond({"error": "Rate limited", "data": {"reason": "rate_limited_redelivery", "retry_after": retry_after}}, 429, headers)

  async def process_for_target(target: dict[str, Any]) -> dict[str, Any]:
    company_id, kind_hint = target["companyId"], target["kindHint"]
    user_id = owners[company_id]
    attachment_outcomes: list[dict[str, Any]] = []

    limit = limits[company_id]
    if not limit.ok:
      # No sender or subject: processing_history is append-only and outside the erasure path.
      await _history(
        session,
        "[invoice-inbox/inbound] RateLimitedDropped append failed:",
        company_id=company_id,
        correlation_id=email_id,
        aggregate_id=email_id,
        event_type="RateLimitedDropped",
        payload={"scope": limit.scope, "retry_after_sec": limit.retry_after_sec, "attachment_count": len(raw_attachments)},
      )
      return {"processed": 0, "reason": "rate_limited", "attachments": []}

    if truncated_count > 0:
      await _history(
        session,
        "[invoice-inbox/inbound] AttachmentsTruncated append failed:",
        company_id=company_id,
        correlation_id=email_id,
        aggregate_id=email_id,
        event_type="AttachmentsTruncated",
        payload={"total": total_attachments, "processed": len(attachments), "dropped": truncated_count},
      )

    ignored = [
      {"id": a.get("id"), "outcome": "ignored", "reason": "signature_image", "mime": pipeline.sanitise_mime(a.get("content_type"))} for a in signature_images
    ]

    async def file_email_body() -> dict[str, Any] | None:
      """The mail body as its own underlag, `{inbox_item_id, duplicate}`. None when there is nothing to file (an empty
      body, a mail-client note next to signature images, a render or upload failure): the caller decides what stays
      behind then."""
      body_doc: dict[str, Any] | None = None
      try:
        body_doc = await render_body_underlag()
      except Exception as err:
        extension_log.error("[invoice-inbox/inbound] Email-body rendering failed:", {"error": error_message(err)})
      if body_doc is None or len(body_doc["buffer"]) > pipeline.MAX_FILE_SIZE:
        return None
      # A retry after success must not duplicate the body document; scoped to the company (#2181). A NULL attachment id is
      # outside the unique index, so overlapping deliveries may have left more than one: the first is taken. A lookup that
      # fails, fails closed: the 500 makes Resend redeliver.
      existing_bodies = await repository.fetch(
        session,
        "SELECT id FROM invoice_inbox_items WHERE company_id = CAST(:c AS uuid) AND resend_email_id = :e AND resend_attachment_id IS NULL LIMIT 1",
        {"c": company_id, "e": email_id},
      )
      if existing_bodies.error is not None:
        raise RuntimeError(f"Body dedupe lookup failed: {existing_bodies.error.get('message')}")
      if existing_bodies.first is not None:
        return {"inbox_item_id": str(existing_bodies.first["id"]), "duplicate": True}
      try:
        result = await pipeline.upload_and_extract(session, user_id, company_id, body_doc, "email", email_meta(kind_hint))
      except Exception as err:
        extension_log.error("[invoice-inbox/inbound] Email-body document failed:", {"error": error_message(err)})
        return None
      return {"inbox_item_id": result.get("inbox_item_id"), "duplicate": False}

    if not document_attachments:
      # Body-only mail: for app-store, SaaS and travel receipts the body IS the receipt.
      body = await file_email_body()
      if body is not None and body["duplicate"]:
        return {"processed": 0, "reason": "email_body_duplicate", "inbox_item_id": body["inbox_item_id"], "attachments": []}
      if body is not None:
        return {"processed": 1, "reason": "email_body", "inbox_item_id": body["inbox_item_id"], "attachments": ignored}
      # The error row, so the mail never vanishes.
      await repository.fetch(
        session,
        """
          INSERT INTO invoice_inbox_items
            (company_id, user_id, status, source, email_from, email_subject, email_received_at, email_body_text, resend_email_id, kind_hint,
             error_message, raw_email_payload)
          VALUES (CAST(:c AS uuid), CAST(:u AS uuid), 'error', 'email', :f, :s, CAST(CAST(:r AS text) AS timestamptz), :b, :e, :k, :m, CAST(:p AS jsonb))
        """,
        {
          "c": company_id,
          "u": user_id,
          "f": from_,
          "s": subject,
          "r": created_at,
          "b": body_text,
          "e": email_id,
          "k": kind_hint,
          "m": "Mejlet innehöll bara signaturbilder och ingen mejltext att spara som underlag" if signature_images else "Email had no attachments",
          "p": _jsonb({"messageId": message_id}),
        },
      )
      return {"processed": 0, "reason": "no_attachments", "attachments": ignored}

    results: list[dict[str, Any]] = []
    attachment_outcomes.extend(ignored)

    def record_upload(attachment_id: Any, result: dict[str, Any], replaced: str | None = None) -> None:
      """What one upload became. 'duplicate_delivery' is an overlapping delivery of this mail that filed the attachment
      first (Resend redelivers while a slow run is still extracting): already received, not a failure, and the rest of the
      mail goes on. 'duplicate_content' is a file the company already had: it joined that earlier item and nothing new was
      filed, so the mail's history must not say it was (PH 225)."""
      skip_reason = result.get("skip_reason")
      duplicate = skip_reason in ("duplicate_delivery", "duplicate_content")
      item_id = result.get("inbox_item_id")
      results.append({"attachment_id": attachment_id, "inbox_item_id": item_id, **({"duplicate": True} if duplicate else {})})
      attachment_outcomes.append(
        {
          "id": attachment_id,
          "outcome": "duplicate" if duplicate else "filed",
          "inbox_item_id": item_id,
          **({"reason": "duplicate_content"} if skip_reason == "duplicate_content" else {}),
          **({"replaced_item_id": replaced} if replaced else {}),
        }
      )

    async def log_rejection(attachment_id: str, attachment_name: str | None, mime: str, reason: str, transient: bool = False) -> str | None:
      """A 'rejected' row so the user sees the drop. The name and type are attacker-controlled: sanitised."""
      try:
        payload: dict[str, Any] = {
          "messageId": message_id,
          "attachment_name": pipeline.sanitise_filename(attachment_name, "unknown"),
          "mime": pipeline.sanitise_mime(mime),
        }
        if transient:
          payload["transient"] = True
        row = (
          await repository.fetch(
            session,
            """
              INSERT INTO invoice_inbox_items
                (company_id, user_id, status, source, email_from, email_subject, email_received_at, email_body_text, resend_email_id,
                 resend_attachment_id, kind_hint, error_message, raw_email_payload)
              VALUES (CAST(:c AS uuid), CAST(:u AS uuid), 'error', 'email', :f, :s, CAST(CAST(:r AS text) AS timestamptz), :b, :e, :a, :k, :m,
                      CAST(:p AS jsonb))
              RETURNING id
            """,
            {
              "c": company_id,
              "u": user_id,
              "f": from_,
              "s": subject,
              "r": created_at,
              "b": body_text,
              "e": email_id,
              "a": attachment_id,
              "k": kind_hint,
              "m": reason[:500],
              "p": _jsonb(payload),
            },
          )
        ).first
        return str(row["id"]) if row is not None else None
      except Exception as insert_err:
        extension_log.error("[invoice-inbox/inbound] Failed to log rejected attachment:", {"error": error_message(insert_err)})
        return None

    # A text/plain part next to any other part of the mail is the mail's plain-text alternative (or an ATT00001.txt): the
    # inbox never takes it, and its rejection row was noise on every forwarded mail (crm#1783). The same for the parts a
    # mail carries for its own sake (an invite, an S/MIME signature, a contact card) next to a part that can be a document
    # (crm#1809). The other part leaves a row whatever becomes of it, so the mail stays visible; alone, they keep their
    # rejection row.
    has_non_text_part, has_document_part = _part_kinds([a.get("content_type") for a in document_attachments])

    for att in document_attachments:
      att_id = att.get("id")
      own_sake = _ignored_part(att.get("content_type"), has_non_text_part, has_document_part)
      if own_sake is not None:
        attachment_outcomes.append({"id": att_id, "outcome": "ignored", **own_sake})
        continue
      replaced_item_id: str | None = None
      try:
        # Scoped to the company: one mail to two inboxes files once per inbox (#2181).
        existing = (
          await repository.fetch(
            session,
            """
              SELECT id, status, raw_email_payload FROM invoice_inbox_items
               WHERE company_id = CAST(:c AS uuid) AND resend_email_id = :e AND resend_attachment_id = :a
            """,
            {"c": company_id, "e": email_id, "a": att_id},
          )
        ).first
        if existing is not None:
          # A row the catch below wrote for a failure on our side is not a filing: a redelivery may try again.
          payload = existing.get("raw_email_payload")
          transient = existing["status"] == "error" and isinstance(payload, dict) and payload.get("transient") is True
          if not transient:
            results.append({"attachment_id": att_id, "inbox_item_id": str(existing["id"]), "duplicate": True})
            attachment_outcomes.append({"id": att_id, "outcome": "duplicate", "inbox_item_id": str(existing["id"])})
            continue
          await repository.fetch(session, "DELETE FROM invoice_inbox_items WHERE id = :id", {"id": existing["id"]})
          replaced_item_id = str(existing["id"])

        download = await resend_inbound.fetch_inbound_attachment(email_id, att_id)

        # Gmail "Forward as attachment" wraps the original mail as message/rfc822: its inner attachments are filed
        # as if they had arrived directly, with the inner mail's subject and sender.
        if download.content_type == "message/rfc822":
          parsed = parse_eml(download.buffer)
          inner_attachments = parsed["attachments"]
          inner_from = parsed["from"] or from_
          inner_subject = parsed["subject"] or subject
          inner_is_signature = [
            is_signature_image(
              {
                "content_type": i["contentType"],
                "content_disposition": i["contentDisposition"],
                "content_id": i["contentId"],
                "size": i["size"],
                # mailparser's "embedded in the body", the signal the outer mail reads from the cid references.
                "embedded": i["related"],
              }
            )
            for i in inner_attachments
          ]
          inner_signature_count = sum(1 for s in inner_is_signature if s)
          if inner_signature_count == len(inner_attachments):
            # A forwarded body-only receipt: the forwarded mail's body is the underlag.
            for i, inner in enumerate(inner_attachments):
              attachment_outcomes.append(
                {"id": f"{att_id}#{i}", "outcome": "ignored", "reason": "signature_image", "mime": pipeline.sanitise_mime(inner["contentType"])}
              )
            inner_body_doc = await render_email_body_underlag(
              {
                "from": inner_from,
                "to": parsed["to"],
                "subject": inner_subject,
                "receivedAt": _iso(parsed["date"]) if parsed["date"] is not None else created_at,
                "messageId": parsed["messageId"] or message_id,
                "html": parsed["html"],
                "text": parsed["text"],
              },
              require_substantive=inner_signature_count > 0,
            )
            if inner_body_doc is not None and len(inner_body_doc["buffer"]) <= pipeline.MAX_FILE_SIZE:
              inner_body_result = await pipeline.upload_and_extract(
                session,
                user_id,
                company_id,
                inner_body_doc,
                "email",
                email_meta(kind_hint, **{"from": inner_from, "subject": inner_subject, "resendAttachmentId": att_id}),
              )
              record_upload(att_id, inner_body_result)
              continue
            rejected_id = await log_rejection(att_id, download.filename, download.content_type, "Det vidarebefordrade meddelandet innehöll inga bilagor")
            results.append({"attachment_id": att_id, "error": "eml_no_inner_attachments"})
            attachment_outcomes.append({"id": att_id, "outcome": "rejected", "reason": "eml_no_inner_attachments", "inbox_item_id": rejected_id})
            continue
          # The parts are filed under their own ids (att#i), never under the .eml's, so the redelivery check above cannot
          # see them. A failed lookup only costs that check: the unique index still holds.
          part_ids = [f"{att_id}#{i}" for i in range(len(inner_attachments)) if not inner_is_signature[i]]
          part_rows = await repository.fetch(
            session,
            """
              SELECT id, resend_attachment_id FROM invoice_inbox_items
               WHERE company_id = CAST(:c AS uuid) AND resend_email_id = :e AND resend_attachment_id = ANY(:ids)
            """,
            {"c": company_id, "e": email_id, "ids": part_ids},
          )
          filed_parts = {row["resend_attachment_id"]: str(row["id"]) for row in part_rows.rows}
          inner_non_text, inner_document = _part_kinds([a["contentType"] for i, a in enumerate(inner_attachments) if not inner_is_signature[i]])
          for i, inner in enumerate(inner_attachments):
            inner_type = pipeline.sanitise_mime(inner["contentType"])
            inner_name = pipeline.sanitise_filename(inner["filename"], f"attachment-{i}")
            inner_buffer = inner["content"]
            if inner_buffer is None:
              continue
            inner_id = f"{att_id}#{i}"
            if inner_is_signature[i]:
              attachment_outcomes.append({"id": inner_id, "outcome": "ignored", "reason": "signature_image", "mime": inner_type})
              continue
            own_sake = _ignored_part(inner["contentType"], inner_non_text, inner_document)
            if own_sake is not None:
              attachment_outcomes.append({"id": inner_id, "outcome": "ignored", **own_sake})
              continue
            if inner_id in filed_parts:
              results.append({"attachment_id": inner_id, "inbox_item_id": filed_parts[inner_id], "duplicate": True})
              attachment_outcomes.append({"id": inner_id, "outcome": "duplicate", "inbox_item_id": filed_parts[inner_id]})
              continue
            if inner_type not in pipeline.EMAIL_ALLOWED_MIME_TYPES:
              rejected_id = await log_rejection(inner_id, inner_name, inner_type, f"Avvisad bilaga från vidarebefordrat mejl: filtypen {inner_type} stöds inte")
              results.append({"attachment_id": inner_id, "error": f"Unsupported type {inner_type}"})
              attachment_outcomes.append(
                {"id": inner_id, "outcome": "rejected", "reason": "unsupported_type", "mime": inner_type, "inbox_item_id": rejected_id}
              )
              continue
            if len(inner_buffer) > pipeline.MAX_FILE_SIZE:
              rejected_id = await log_rejection(inner_id, inner_name, inner_type, "Bilagan i det vidarebefordrade mejlet är för stor")
              results.append({"attachment_id": inner_id, "error": "Inner attachment too large"})
              attachment_outcomes.append({"id": inner_id, "outcome": "rejected", "reason": "too_large", "inbox_item_id": rejected_id})
              continue
            inner_bytes = pipeline.ensure_html_document(inner_buffer.decode("utf-8", errors="replace")) if inner_type == "text/html" else inner_buffer
            inner_result = await pipeline.upload_and_extract(
              session,
              user_id,
              company_id,
              {"name": inner_name, "buffer": inner_bytes, "type": inner_type},
              "email",
              email_meta(kind_hint, **{"from": inner_from, "subject": inner_subject, "resendAttachmentId": inner_id}),
            )
            record_upload(inner_id, inner_result)
          continue

        if download.content_type not in pipeline.EMAIL_ALLOWED_MIME_TYPES:
          rejected_id = await log_rejection(att_id, download.filename, download.content_type, f"Avvisad: filtypen {download.content_type} stöds inte")
          results.append({"attachment_id": att_id, "error": f"Unsupported type {download.content_type}"})
          attachment_outcomes.append(
            {
              "id": att_id,
              "outcome": "rejected",
              "reason": "unsupported_type",
              "mime": pipeline.sanitise_mime(download.content_type),
              "inbox_item_id": rejected_id,
            }
          )
          continue
        if len(download.buffer) > pipeline.MAX_FILE_SIZE:
          rejected_id = await log_rejection(att_id, download.filename, download.content_type, "Bilagan är för stor")
          results.append({"attachment_id": att_id, "error": "Attachment too large"})
          attachment_outcomes.append({"id": att_id, "outcome": "rejected", "reason": "too_large", "inbox_item_id": rejected_id})
          continue

        # Attached .html invoices are often fragments: wrapped into a self-contained document.
        attachment_bytes = (
          pipeline.ensure_html_document(download.buffer.decode("utf-8", errors="replace")) if download.content_type == "text/html" else download.buffer
        )
        result = await pipeline.upload_and_extract(
          session,
          user_id,
          company_id,
          {"name": download.filename, "buffer": attachment_bytes, "type": download.content_type},
          "email",
          email_meta(kind_hint, resendAttachmentId=att_id),
        )
        record_upload(att_id, result, replaced_item_id)
      except Exception as err:
        extension_log.error("[invoice-inbox/inbound] Attachment processing failed:", {"error": error_message(err)})
        message = error_message(err) or "Unknown error"
        results.append({"attachment_id": att_id, "error": message})
        # An error row keeps the attachment in the inbox, where the user can see it and send it again (#2181);
        # skipped when the upload got as far as its own row before throwing.
        failed_item_id: str | None
        try:
          partial = (
            await repository.fetch(
              session,
              "SELECT id FROM invoice_inbox_items WHERE company_id = CAST(:c AS uuid) AND resend_email_id = :e AND resend_attachment_id = :a",
              {"c": company_id, "e": email_id, "a": att_id},
            )
          ).first
          failed_item_id = str(partial["id"]) if partial is not None else None
        except Exception:
          failed_item_id = None
        if not failed_item_id:
          failed_item_id = await log_rejection(
            att_id,
            att.get("filename"),
            att.get("content_type") or "application/octet-stream",
            f"Bilagan kunde inte tas emot: {message[:200]}. Skicka den igen.",
            True,
          )
        failed: dict[str, Any] = {"id": att_id, "outcome": "failed", "inbox_item_id": failed_item_id}
        if replaced_item_id:
          failed["replaced_item_id"] = replaced_item_id
        attachment_outcomes.append(failed)

    # Every attachment was refused (a calendar invite, a type outside the allowlist, too large) and none was filed: the
    # body is then filed the way a body-only mail is. A booking confirmation whose only attachment was an .ics left an
    # error row and no document at all, though its body was the receipt. Only for a substantive body, and not when an
    # attachment failed on our side: that one is the likelier receipt and its error row asks for it again.
    only_refused = all(o["outcome"] in ("rejected", "ignored") for o in attachment_outcomes)
    if only_refused and is_substantive_body(email_body_to_text(full_email.get("html"), full_email.get("text"))):
      body = await file_email_body()
      if body is not None:
        return {
          "processed": len(results) + (0 if body["duplicate"] else 1),
          "reason": "email_body_duplicate" if body["duplicate"] else "email_body",
          "inbox_item_id": body["inbox_item_id"],
          "results": results,
          "attachments": attachment_outcomes,
        }

    return {"processed": len(results), "results": results, "attachments": attachment_outcomes}

  outcomes: list[tuple[dict[str, Any], dict[str, Any]]] = []
  for target in targets:
    outcome = await process_for_target(target)
    outcomes.append((target, outcome))
    # One durable record per mail and inbox, whatever became of it (#2181). Ids and a closed vocabulary only.
    await _history(
      session,
      "[invoice-inbox/inbound] InboundMailReceived append failed:",
      company_id=target["companyId"],
      correlation_id=email_id,
      aggregate_id=email_id,
      event_type="InboundMailReceived",
      payload={
        "inbox_id": target["inboxId"],
        "tags": target["tags"],
        "unknown_tag_count": target["unknownTagCount"],
        "kind_hint": target["kindHint"],
        "tag_conflict": target["tagConflict"],
        "outcome": outcome.get("reason") or "attachments",
        "attachment_count": total_attachments,
        "inbox_item_id": outcome.get("inbox_item_id"),
        "attachments": outcome["attachments"],
      },
    )

  for target in deferred_targets:
    await _history(
      session,
      "[invoice-inbox/inbound] InboundMailReceived (capped) append failed:",
      company_id=target["companyId"],
      correlation_id=email_id,
      aggregate_id=email_id,
      event_type="InboundMailReceived",
      payload={
        "inbox_id": target["inboxId"],
        "tags": target["tags"],
        "unknown_tag_count": target["unknownTagCount"],
        "kind_hint": target["kindHint"],
        "tag_conflict": target["tagConflict"],
        "outcome": "fan_out_capped",
        "attachment_count": total_attachments,
        "inbox_item_id": None,
        "attachments": [],
      },
    )

  # The mail itself, per company that took it in: sender, text, headers and the whole .eml. After the filing so what it
  # produced is known; best effort, it never changes the answer below.
  await record_inbound_mail_arrivals(
    session,
    email=full_email,
    event={"email_id": email_id, "from": from_, "to": to, "subject": subject, "message_id": message_id, "created_at": created_at},
    targets=[
      {
        "company_id": target["companyId"],
        "inbox_id": target["inboxId"],
        "tags": target["tags"],
        "reason": outcome.get("reason"),
        "inbox_item_id": outcome.get("inbox_item_id"),
        "attachments": outcome["attachments"],
      }
      for target, outcome in outcomes
    ],
  )

  def summary(outcome: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"processed": outcome["processed"]}
    if outcome.get("reason"):
      out["reason"] = outcome["reason"]
    if outcome.get("inbox_item_id"):
      out["inbox_item_id"] = outcome["inbox_item_id"]
    if outcome.get("results") is not None:
      out["results"] = outcome["results"]
    return out

  if len(outcomes) == 1 and not deferred_targets:
    return respond({"data": summary(outcomes[0][1])})
  data: dict[str, Any] = {
    "processed": sum(o["processed"] for _, o in outcomes),
    "targets": [{"company_id": t["companyId"], **summary(o)} for t, o in outcomes],
  }
  if deferred_targets:
    data["deferred"] = [{"company_id": t["companyId"], "reason": "fan_out_capped"} for t in deferred_targets]
  return respond({"data": data})
