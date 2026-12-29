"""The thin slice of the Gmail API the hunt needs: search, read headers, fetch an attachment (port of
src/extensions/general/mail/lib/gmail-client.ts). Nothing here writes, because the granted scope cannot."""

import re
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, Final, NamedTuple
from urllib.parse import urlencode

from api.common import fetch as fetch_module
from api.common.abort import AbortSignal
from api.common.js_error import js_slice
from api.common.js_regex import js_re
from api.documents.html_markup import js_ascii_i, replace_up_to_last_closer
from api.mail.token_crypto import b64url_decode
from api.mail.types import MailCandidate

API: Final = "https://gmail.googleapis.com/gmail/v1/users/me"

# Mailboxes are searched together, so one stalled request would hold the whole company's hunt open. A timeout turns that into
# one mailbox missing from tonight's sweep.
GMAIL_TIMEOUT_MS: Final = 15_000

# Hits to consider per mailbox per purchase.
MAX_RESULTS: Final = 8

# Longest body worth carrying: a receipt states its total near the top.
MAX_BODY_CHARS: Final = 2500

type _Part = dict[str, Any]

_STYLE_BLOCK = re.compile(r"<style.*?</style>", re.IGNORECASE | re.ASCII | re.DOTALL)
_STYLE_END = js_ascii_i(r"<\/style>")
_TAG = js_re(r"<[^>]+>")
_BLANK_ENTITIES = js_ascii_i(r"&nbsp;|&zwnj;|&#847;")
_AMP = js_ascii_i(r"&amp;")
_WHITESPACE = js_re(r"\s+")
# Inline logos, not receipts.
_INLINE_IMAGE = js_ascii_i(r"^image\/(png|gif)$")


class GmailAttachment(NamedTuple):
  filename: str
  mime_type: str


def _walk(part: _Part | None) -> Iterator[_Part]:
  """The MIME tree in document order."""
  if not part:
    return
  yield part
  for child in part.get("parts") or []:
    yield from _walk(child)


def _part_body(part: _Part) -> dict[str, Any]:
  return part.get("body") or {}


def _readable_body(msg: dict[str, Any]) -> str:
  """The readable text of a mail. Already on the wire (format=full is required to see the parts tree at all), and where the
  two facts a forwarded receipt hides live: the original sender and date, written into the "Vidarebefordrat meddelande" header
  that Gmail's 200-character snippet cuts off."""
  chunks = [
    b64url_decode(data).decode("utf-8", errors="replace")
    for part in _walk(msg.get("payload"))
    if part.get("mimeType") in ("text/plain", "text/html") and (data := _part_body(part).get("data"))
  ]
  # Markup that is never closed is read in time that grows with the body (api.documents.html_markup).
  without_styles = replace_up_to_last_closer("\n".join(chunks), _STYLE_BLOCK, " ", _STYLE_END)
  text = replace_up_to_last_closer(without_styles, _TAG, " ", ">")
  text = _AMP.sub("&", _BLANK_ENTITIES.sub(" ", text))
  return js_slice(_WHITESPACE.sub(" ", text).strip(" "), MAX_BODY_CHARS)


def _header(msg: dict[str, Any], name: str) -> str | None:
  headers = (msg.get("payload") or {}).get("headers") or []
  return next((h.get("value") for h in headers if h["name"].lower() == name.lower()), None)


def _attachments(payload: _Part | None) -> list[tuple[str, str]]:
  """(id, filename) of the attachments anywhere in the MIME tree, ignoring inline images."""
  return [
    (attachment_id, part["filename"])
    for part in _walk(payload)
    if (attachment_id := _part_body(part).get("attachmentId")) and part.get("filename") and not _INLINE_IMAGE.search(part.get("mimeType") or "")
  ]


async def _gmail_fetch(access_token: str, path: str) -> dict[str, Any]:
  response = await fetch_module.fetch(f"{API}{path}", {"headers": {"Authorization": f"Bearer {access_token}"}, "signal": AbortSignal.timeout(GMAIL_TIMEOUT_MS)})
  if not response.is_success:
    try:
      await response.aread()
      text = response.text
    except Exception:
      text = ""
    raise RuntimeError(f"Gmail {response.status_code}: {js_slice(text, 200)}")
  await response.aread()
  return response.json()


async def get_mailbox_address(access_token: str) -> str | None:
  """The address of the mailbox a token belongs to, from Gmail's own profile endpoint, which gmail.readonly covers. It is the
  unique key of a connection: without it two grants for the same company could not be told apart."""
  data = await _gmail_fetch(access_token, "/profile")
  return (data.get("emailAddress") or "").strip() or None


async def search_message_ids(access_token: str, query: str, max_results: int = MAX_RESULTS) -> list[str]:
  data = await _gmail_fetch(access_token, f"/messages?{urlencode({'q': query, 'maxResults': str(max_results)})}")
  return [message["id"] for message in data.get("messages") or []]


# Messages already read, keyed by connection and id: one receipt mail answers several purchases' queries, so the same message
# was downloaded dozens of times per run. A mail's content never changes, so this needs no invalidation; the cap keeps a
# long-lived server from growing without bound.
_summary_cache: dict[tuple[str, str], MailCandidate] = {}
SUMMARY_CACHE_MAX: Final = 1_000


def _received_at(msg: dict[str, Any]) -> str | None:
  if not msg.get("internalDate"):
    return _header(msg, "Date")
  ms = int(msg["internalDate"])
  return datetime.fromtimestamp(ms // 1000, UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{ms % 1000:03d}Z"


async def get_message_summary(access_token: str, message_id: str, connection_id: str, mailbox: str) -> MailCandidate:
  """Subject, sender, date and which parts are attachments.

  `format=full` rather than `format=metadata`: metadata omits `payload.parts` entirely, so every message looked attachment-free
  and the hunt could never file anything. The body therefore comes down the wire too, and is stored nowhere: only attachment
  bytes are ever persisted, and only after a match."""
  cache_key = (connection_id, message_id)
  if (cached := _summary_cache.get(cache_key)) is not None:
    return cached

  msg = await _gmail_fetch(access_token, f"/messages/{message_id}?format=full")
  attachments = _attachments(msg.get("payload"))
  candidate: MailCandidate = {
    "connectionId": connection_id,
    "mailbox": mailbox,
    "provider": "gmail",
    "messageId": msg["id"],
    "subject": _header(msg, "Subject"),
    "from": _header(msg, "From"),
    "receivedAt": _received_at(msg),
    # A receipt with no attachment is usually the mail body itself; the caller decides whether to render it.
    "attachmentIds": [attachment_id for attachment_id, _ in attachments],
    "attachmentNames": [filename for _, filename in attachments],
    "snippet": msg.get("snippet"),
    "bodyText": _readable_body(msg),
    "bodyIsReceipt": not attachments,
  }
  # Oldest out first: the working set of one run is what matters.
  if len(_summary_cache) >= SUMMARY_CACHE_MAX:
    _summary_cache.pop(next(iter(_summary_cache)), None)
  _summary_cache[cache_key] = candidate
  return candidate


def clear_message_cache() -> None:
  """Drop everything read so far."""
  _summary_cache.clear()


async def fetch_attachment_bytes(access_token: str, message_id: str, attachment_id: str) -> bytes | None:
  data = (await _gmail_fetch(access_token, f"/messages/{message_id}/attachments/{attachment_id}")).get("data")
  return b64url_decode(data) if data else None


async def describe_attachment(access_token: str, message_id: str, attachment_id: str) -> GmailAttachment | None:
  """Filename and MIME type live on the message, not on the attachment response, so they are read back from the parts tree."""
  msg = await _gmail_fetch(access_token, f"/messages/{message_id}?format=full")
  for part in _walk(msg.get("payload")):
    if _part_body(part).get("attachmentId") == attachment_id:
      return GmailAttachment(part.get("filename") or "underlag.pdf", part.get("mimeType") or "application/octet-stream")
  return None
