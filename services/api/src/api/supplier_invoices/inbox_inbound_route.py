"""The invoice inbox's Resend Inbound webhook, POST /extensions/ext/invoice-inbox/inbound (Svix-signed, no user auth;
src/extensions/general/invoice-inbox/index.ts, purchasing.api.02).

Every shared-domain recipient is read (#2181): one mail can name the same inbox under two tags, or two inboxes at
once. Verified custom domains come after, only when no shared address resolved, and are catch-all by design. Each
addressed inbox gets the mail's attachments filed (signature-sized inline images ignored, a body-only mail rendered to
a PDF underlag, a Gmail "forward as attachment" unwrapped), and one InboundMailReceived history record whatever became
of it. The fan-out is capped at five inboxes; the rest are recorded as fan_out_capped, never downloaded.

The TS wrote with a service-role client (the webhook has no user): here the handler uses the request's session with a
system actor, and every statement names the company it acts for. mailparser is the stdlib `email` package
(policy=default).
"""

import email
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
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
from api.supplier_invoices import custom_domains, resend_inbound
from api.supplier_invoices import upload_and_extract as pipeline
from api.supplier_invoices.email_body_underlag import is_signature_image, render_email_body_underlag
from api.supplier_invoices.inbox_common import check_inbox_quota, extension_log, respond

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


def _leaf_parts(part: EmailMessage) -> list[EmailMessage]:
  """Every non-multipart node in tree order; a message/rfc822 part is a leaf, as in mailparser."""
  if part.get_content_maintype() == "multipart" and isinstance(part.get_payload(), list):
    return [leaf for child in part.iter_parts() for leaf in _leaf_parts(child)]  # type: ignore[arg-type]
  return [part]


def _parse_eml(raw: bytes) -> dict[str, Any]:
  """mailparser's simpleParser, as far as the webhook reads it: from/to text, subject, date, message id, the html and
  text parts, and the attachments (non-body parts, inline images included) with their metadata and bytes."""
  msg = email.message_from_bytes(raw, policy=policy.default)
  assert isinstance(msg, EmailMessage)
  html_part = msg.get_body(preferencelist=("html",))
  text_part = msg.get_body(preferencelist=("plain",))
  body_parts = [part for part in (html_part, text_part) if part is not None]
  attachments = []
  for part in _leaf_parts(msg):
    if any(part is body for body in body_parts):
      continue
    if part.get_content_type() == "message/rfc822":
      inner = part.get_payload()
      content = inner[0].as_bytes() if isinstance(inner, list) and inner else b""
    else:
      payload = part.get_payload(decode=True)
      content = payload if isinstance(payload, bytes) else b""
    attachments.append(
      {
        "contentType": part.get_content_type(),
        "contentDisposition": part.get_content_disposition(),
        "contentId": part.get("Content-ID"),
        "size": len(content) if content is not None else 0,
        "filename": part.get_filename(),
        "content": content,
      }
    )
  date = None
  if msg.get("Date"):
    try:
      date = parsedate_to_datetime(str(msg["Date"]))
    except (TypeError, ValueError):
      date = None
  to = msg.get("To")
  return {
    "from": str(msg["From"]) if msg.get("From") else None,
    "to": str(to) if to else None,
    "subject": str(msg["Subject"]) if msg.get("Subject") else None,
    "date": date,
    "messageId": str(msg["Message-ID"]) if msg.get("Message-ID") else None,
    "html": html_part.get_content() if html_part is not None else None,
    "text": text_part.get_content() if text_part is not None else None,
    "attachments": attachments,
  }


def _iso(value: datetime) -> str:
  return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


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

  # Resend pushes domain.* lifecycle events to the same webhook: verification flips without "Kontrollera igen".
  if event.get("type") == "domain.updated":
    data = event.get("data") or {}
    matched = await custom_domains.apply_domain_status_from_webhook(session, {k: data[k] for k in ("id", "status", "records") if k in data})
    return respond({"data": {"domain_updated": matched}})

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
    if inbox["status"] != "active":
      shared_inbox_status = shared_inbox_status if shared_inbox_status is not None else inbox["status"]
      continue
    # Two active addresses of one company file once.
    if any(t["companyId"] == str(inbox["company_id"]) for t in targets):
      continue
    # The sender-declared kind from the +lev / +ver tag, set only from the addresses that resolved this company.
    kind_hint, conflict = resend_inbound.resolve_kind_hint_for_tags(group.tags)
    known, unknown_count = resend_inbound.split_known_inbox_tags(group.tags)
    targets.append(
      {
        "companyId": str(inbox["company_id"]),
        "inboxId": str(inbox["id"]),
        "customDomain": False,
        "tags": known,
        "unknownTagCount": unknown_count,
        "kindHint": kind_hint,
        "tagConflict": conflict,
      }
    )

  if not targets:
    domain_lower = domain.lower()
    custom = [d for _, d in resend_inbound.parse_recipients(to) if d != domain_lower]
    if custom:
      match = await custom_domains.find_company_for_recipient_domains(session, custom)
      if match is not None:
        targets.append(
          {"companyId": match["companyId"], "inboxId": None, "customDomain": True, "tags": [], "unknownTagCount": 0, "kindHint": None, "tagConflict": False}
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
  signature_images = [a for a in attachments if is_signature_image(a)]
  document_attachments = [a for a in attachments if not is_signature_image(a)]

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

  async def process_for_target(target: dict[str, Any]) -> dict[str, Any]:
    company_id, kind_hint = target["companyId"], target["kindHint"]
    user_id = owners[company_id]
    attachment_outcomes: list[dict[str, Any]] = []

    # Acknowledge and drop on the cap: a 429 would only make Resend retry and burn more budget.
    limit = await check_inbox_quota(session, company_id)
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

    if not document_attachments:
      # Body-only mail: for app-store, SaaS and travel receipts the body IS the receipt.
      body_doc: dict[str, Any] | None = None
      try:
        body_doc = await render_body_underlag()
      except Exception as err:
        extension_log.error("[invoice-inbox/inbound] Email-body rendering failed:", {"error": error_message(err)})
      if body_doc is not None and len(body_doc["buffer"]) <= pipeline.MAX_FILE_SIZE:
        # A retry after success must not duplicate the body document; scoped to the company (#2181).
        existing_body = (
          await repository.fetch(
            session,
            "SELECT id FROM invoice_inbox_items WHERE company_id = CAST(:c AS uuid) AND resend_email_id = :e AND resend_attachment_id IS NULL",
            {"c": company_id, "e": email_id},
          )
        ).first
        if existing_body is not None:
          return {"processed": 0, "reason": "email_body_duplicate", "inbox_item_id": str(existing_body["id"]), "attachments": []}
        try:
          result = await pipeline.upload_and_extract(session, user_id, company_id, body_doc, "email", email_meta(kind_hint))
          return {"processed": 1, "reason": "email_body", "inbox_item_id": result.get("inbox_item_id"), "attachments": ignored}
        except Exception as err:
          # Fall through to the error row so the mail never vanishes.
          extension_log.error("[invoice-inbox/inbound] Email-body document failed:", {"error": error_message(err)})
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

    for att in document_attachments:
      att_id = att.get("id")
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
          parsed = _parse_eml(download.buffer)
          inner_attachments = parsed["attachments"]
          inner_from = parsed["from"] or from_
          inner_subject = parsed["subject"] or subject
          inner_is_signature = [
            is_signature_image(
              {"content_type": i["contentType"], "content_disposition": i["contentDisposition"], "content_id": i["contentId"], "size": i["size"]}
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
              results.append({"attachment_id": att_id, "inbox_item_id": inner_body_result.get("inbox_item_id")})
              attachment_outcomes.append({"id": att_id, "outcome": "filed", "inbox_item_id": inner_body_result.get("inbox_item_id")})
              continue
            rejected_id = await log_rejection(att_id, download.filename, download.content_type, "Det vidarebefordrade meddelandet innehöll inga bilagor")
            results.append({"attachment_id": att_id, "error": "eml_no_inner_attachments"})
            attachment_outcomes.append({"id": att_id, "outcome": "rejected", "reason": "eml_no_inner_attachments", "inbox_item_id": rejected_id})
            continue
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
            results.append({"attachment_id": inner_id, "inbox_item_id": inner_result.get("inbox_item_id")})
            attachment_outcomes.append({"id": inner_id, "outcome": "filed", "inbox_item_id": inner_result.get("inbox_item_id")})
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
        results.append({"attachment_id": att_id, "inbox_item_id": result.get("inbox_item_id")})
        outcome: dict[str, Any] = {"id": att_id, "outcome": "filed", "inbox_item_id": result.get("inbox_item_id")}
        if replaced_item_id:
          outcome["replaced_item_id"] = replaced_item_id
        attachment_outcomes.append(outcome)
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
        "custom_domain": target["customDomain"],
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
        "custom_domain": target["customDomain"],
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
