"""The arrival of one inbound mail (Resend), per company it reached (port of
src/extensions/general/invoice-inbox/lib/inbound-arrival.ts).

The webhook files attachments and the body as underlag; this records the mail itself: who sent it to whom, the subject
and text, trimmed headers, and the whole message as it came (.eml, through Resend's raw download), so the Inkorg can
show the original and an agent can read all of it. A forwarded message/rfc822 attachment is inside that .eml too.

Best effort throughout: a failure here never changes what the webhook answers or files (api.documents.arrivals never
raises).
"""

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Final, NotRequired, TypedDict

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import js_slice
from api.common.logger import create_logger
from api.documents import repository
from api.documents.arrivals import ArrivalOriginalBytes, ArrivalOutputInput, ArrivalOutputRole, link_arrival_outputs, record_arrival

log = create_logger("invoice-inbox/inbound-arrival")

# Above any real supplier mail; Resend's own inbound limit is lower.
MAX_RAW_EMAIL_BYTES: Final = 40 * 1024 * 1024
_RAW_DOWNLOAD_TIMEOUT_S = 20

_MAX_HEADERS = 60
_MAX_HEADER_VALUE_CHARS = 1_000

# Transport signatures and provider tracking: bulk without meaning to a reader. They stay in the .eml.
_DROPPED_HEADER = re.compile(
  r"""dkim-signature|arc-seal|arc-message-signature|arc-authentication-results|x-google-dkim-signature|x-gm-message-state
    |x-google-smtp-source|x-received|x-ms-exchange-.*|x-forefront-.*|x-microsoft-antispam.*""",
  re.IGNORECASE | re.VERBOSE,
)

_BODY_REASONS = frozenset({"email_body", "email_body_duplicate"})


def trim_email_headers(headers: Mapping[str, Any] | None) -> dict[str, str]:
  """trimEmailHeaders: the headers worth reading next to the mail, capped."""
  out: dict[str, str] = {}
  kept = 0
  for name, value in (headers or {}).items():
    if kept >= _MAX_HEADERS:
      break
    key = name.lower()
    if _DROPPED_HEADER.fullmatch(key):
      continue
    out[key] = js_slice("" if value is None else str(value), _MAX_HEADER_VALUE_CHARS)
    kept += 1
  return out


def _http_client() -> httpx.AsyncClient:
  return httpx.AsyncClient(timeout=_RAW_DOWNLOAD_TIMEOUT_S, follow_redirects=True)


async def download_raw_email(email: Mapping[str, Any]) -> ArrivalOriginalBytes | None:
  """downloadRawEmail: the whole received message. None when Resend offers no raw copy or an empty one; raises when it is
  missing, too large or unreachable: the arrival is recorded without its original then, and says so in source_meta."""
  url = (email.get("raw") or {}).get("download_url")
  if not url:
    return None
  async with asyncio.timeout(_RAW_DOWNLOAD_TIMEOUT_S), _http_client() as client, client.stream("GET", url) as response:
    if not response.is_success:
      raise RuntimeError(f"raw download returned {response.status_code}")
    declared = response.headers.get("content-length", "0")
    if declared.isdecimal() and int(declared) > MAX_RAW_EMAIL_BYTES:
      raise RuntimeError(f"raw message too large ({declared} bytes)")
    data = bytearray()
    async for part in response.aiter_bytes():
      data += part
      if len(data) > MAX_RAW_EMAIL_BYTES:
        raise RuntimeError(f"raw message too large (over {MAX_RAW_EMAIL_BYTES} bytes)")
  if not data:
    return None
  return {"bytes": bytes(data), "filename": f"{email['id']}.eml", "mime": "message/rfc822"}


class InboundMailTargetOutcome(TypedDict):
  """What the webhook did for one company: the parts of its outcome this needs."""

  company_id: str
  inbox_id: str | None
  tags: list[str]
  reason: NotRequired[str | None]
  # The body underlag (or its duplicate) when the body was filed.
  inbox_item_id: NotRequired[str | None]
  # {id, outcome, inbox_item_id?} per attachment.
  attachments: list[dict[str, Any]]


def _fetch_once(email: Mapping[str, Any]) -> Callable[[], Awaitable[ArrivalOriginalBytes | None]]:
  """One download for the mail, however many companies it reached (a failure is remembered too), and none when every
  arrival is already recorded (a Resend redelivery)."""
  raw: asyncio.Task[ArrivalOriginalBytes | None] | None = None

  async def fetch_raw() -> ArrivalOriginalBytes | None:
    nonlocal raw
    if raw is None:
      raw = asyncio.create_task(download_raw_email(email))
    return await raw

  return fetch_raw


async def record_inbound_mail_arrivals(
  session: AsyncSession, *, email: Mapping[str, Any], event: Mapping[str, Any], targets: Sequence[InboundMailTargetOutcome]
) -> None:
  """recordInboundMailArrivals: record the mail's arrival for each company that took it in, and link the inbox items it
  produced and their documents. A rate-limited drop is not an arrival (nothing entered); fan-out-capped companies never
  reach here."""
  fetch_raw = _fetch_once(email)

  def of_mail(key: str) -> Any:
    return email[key] if email.get(key) is not None else event.get(key)

  for target in targets:
    if target.get("reason") == "rate_limited":
      continue
    company_id = target["company_id"]
    try:
      html = email.get("html")
      recorded = await record_arrival(
        session,
        {
          "company_id": company_id,
          "source": "intake_email",
          "source_ref": event["email_id"],
          "received_at": event.get("created_at") or email.get("created_at") or "",
          "sender": {"from": of_mail("from"), "to": of_mail("to"), "cc": email.get("cc") or [], "reply_to": email.get("reply_to") or []},
          "subject": of_mail("subject"),
          "message_text": email.get("text"),
          "fetched_by": {"type": "webhook", "label": "resend-inbound"},
          "source_meta": {
            "message_id": of_mail("message_id"),
            "inbox_id": target["inbox_id"],
            "tags": target["tags"],
            "headers": trim_email_headers(email.get("headers")),
            "has_html": isinstance(html, str) and len(html) > 0,
            "attachments": [{key: a.get(key) for key in ("id", "filename", "content_type", "size")} for a in email.get("attachments") or []],
            **({} if (email.get("raw") or {}).get("download_url") else {"original_missing": "no_raw_from_provider"}),
          },
          "original": fetch_raw,
        },
      )
      if not recorded:
        continue

      # The inbox items this mail produced, each with its document.
      roles: dict[str, ArrivalOutputRole] = {}
      body_item = target.get("inbox_item_id")
      if body_item and target.get("reason") in _BODY_REASONS:
        roles[body_item] = "body"
      for attachment in target["attachments"]:
        if attachment.get("inbox_item_id"):
          roles.setdefault(attachment["inbox_item_id"], "attachment")
      if not roles:
        continue

      items = await repository.fetch(
        session,
        "SELECT id::text AS id, document_id::text AS document_id FROM invoice_inbox_items "
        + "WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))",
        {"c": company_id, "ids": list(roles)},
      )
      if items.error is not None:
        raise RuntimeError(items.error.get("message"))
      document_of = {i["id"]: i["document_id"] for i in items.rows}

      outputs: list[ArrivalOutputInput] = []
      for position, (item_id, role) in enumerate(roles.items()):
        document_id = document_of.get(item_id)
        if document_id:
          outputs.append({"kind": "document", "id": document_id, "role": role, "position": position})
        outputs.append({"kind": "inbox_item", "id": item_id, "role": role, "position": position})
      await link_arrival_outputs(session, recorded["arrival"], outputs)
    except Exception as err:
      log.error("inbound mail arrival failed", err, {"companyId": company_id, "entityId": event.get("email_id")})  # noqa: TRY400 - log.error, as the TS logged it
