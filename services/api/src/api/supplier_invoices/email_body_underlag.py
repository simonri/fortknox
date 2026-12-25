"""A receipt that IS the mail body (#2751): port of src/extensions/general/invoice-inbox/lib/email-body-underlag.tsx,
ported early by purchasing.api.02 for the inbound webhook (the file row is purchasing.web.04's; its test file stays
with it).

App-store, SaaS and travel receipts arrive with no attachment: the body is the underlag. Such a mail becomes one
archived PDF, a header block (from, to, subject, received at, message id) and the body text, with the received parts
(the HTML and/or text part, byte for byte) embedded in the same PDF as file attachments. One WORM document then carries
both the readable rendering and the original (BFL 7 kap 2 § and 6 §). Swedish only: underlag is räkenskapsinformation.

react-pdf + pdf-lib are a Jinja2 template rendered by WeasyPrint, which embeds the originals itself (PLAN 4.6). The
text mapping for the TS's standard Helvetica font (pdf_safe_text) is kept as is, so the rendering says the same thing.
"""

import io
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import anyio

from api.common.dates import today_iso_stockholm
from api.common.js_error import js_slice
from api.common.js_regex import js_re
from api.common.pdf.number_text import js_date_parse_ms
from api.common.pdf.render import PDF_DIR, render_html
from api.common.zod import js_trim
from api.supplier_invoices.extract_invoice_fields import html_to_text
from api.supplier_invoices.upload_and_extract import sanitise_filename

TEMPLATES = Path(__file__).parent / "templates"

SIGNATURE_IMAGE_MAX_BYTES = 64 * 1024
"""Inline images at or under this size are signature logos, tracking pixels and mail-client decorations."""

SUBSTANTIVE_BODY_MIN_CHARS = 120
"""Next to signature images a body is filed only with this much text (without whitespace)."""

MAX_RENDERED_BODY_CHARS = 200_000
"""Rendering budget; the embedded original keeps the rest."""

HEADER_VALUE_MAX = 500
_STOCKHOLM = ZoneInfo("Europe/Stockholm")
_WS = js_re(r"\s+")
_TRAILING_WS = js_re(r"\s+$")
_ANGLE_BRACKETS = js_re(r"^<|>$")
_STRAY_PERCENT = js_re(r"%(?![0-9A-Fa-f]{2})")
_CID_REFERENCE = js_re(r"\bcid:([^'\"\s>)]+)", "i")


def _js_length(s: str) -> int:
  return len(s.encode("utf-16-le", "surrogatepass")) // 2


def is_signature_image(att: dict[str, Any]) -> bool:
  """A small inline image: never underlag on its own. A missing disposition with a content id is inline in practice, and
  so is a part the HTML body shows (`embedded`: its content id is referenced as `cid:`, or it sits in the body's
  multipart/related) whatever its disposition says: Booking.com marks those as attachments. An unknown size may be a
  photo and stays a document."""
  content_type = js_trim(str(att.get("content_type") or "").lower())
  if not content_type.startswith("image/"):
    return False
  disposition = js_trim(str(att.get("content_disposition") or "").lower())
  inline = disposition.startswith("inline") or (disposition == "" and bool(att.get("content_id"))) or att.get("embedded") is True
  if not inline:
    return False
  size = att.get("size")
  return isinstance(size, int | float) and not isinstance(size, bool) and 0 <= size <= SIGNATURE_IMAGE_MAX_BYTES


def normalise_content_id(content_id: str | None) -> str:
  """A content id in the form a `cid:` reference uses: without the angle brackets of the Content-ID header, URL-decoded
  (RFC 2392), lowercased."""
  bare = js_trim(_ANGLE_BRACKETS.sub("", js_trim(content_id or "")))
  # decodeURIComponent throws on a stray "%" or bytes that are not UTF-8: then the id is kept as it is.
  if _STRAY_PERCENT.search(bare) is None:
    try:
      bare = unquote(bare, errors="strict")
    except UnicodeDecodeError:
      pass
  return bare.lower()


def content_ids_referenced_by_html(html: str | None) -> set[str]:
  """The content ids an HTML body embeds (`<img src="cid:...">`, CSS `url(cid:...)`), normalised."""
  return {cid for match in _CID_REFERENCE.finditer(html or "") if (cid := normalise_content_id(match.group(1)))}


def email_body_to_text(html: str | None, text: str | None) -> str:
  """The readable text of a mail body: the sender's own text part when it is a complete rendering, else the
  flattened HTML part."""
  from_html = html_to_text(html, MAX_RENDERED_BODY_CHARS) if html and js_trim(html) else ""
  from_text = js_slice(js_trim(re.sub(r"[ \t]+\n", "\n", re.sub(r"\r\n?", "\n", text or ""))), MAX_RENDERED_BODY_CHARS)
  if not from_html:
    return from_text
  if not from_text:
    return from_html

  def compact(s: str) -> int:
    return _js_length(_WS.sub("", s))

  return from_text if compact(from_text) * 2 >= compact(from_html) else from_html


def is_substantive_body(text: str) -> bool:
  return _js_length(_WS.sub("", text)) >= SUBSTANTIVE_BODY_MIN_CHARS


# ── Text made safe for a standard PDF font (WinAnsi) ─────────────────────────────────────────────────────────────

_WINANSI_EXTRA = frozenset(
  {
    0x20AC, 0x201A, 0x0192, 0x201E, 0x2026, 0x2020, 0x2021, 0x02C6, 0x2030, 0x0160, 0x2039, 0x0152,
    0x017D, 0x2018, 0x2019, 0x201C, 0x201D, 0x2022, 0x2013, 0x2014, 0x02DC, 0x2122, 0x0161, 0x203A,
    0x0153, 0x017E, 0x0178,
  }
)  # fmt: skip


def _is_winansi(code: int) -> bool:
  return 0x20 <= code <= 0x7E or 0xA0 <= code <= 0xFF or code in _WINANSI_EXTRA


def _is_dropped_symbol(code: int) -> bool:
  return 0x1F000 <= code <= 0x1FAFF or 0x2600 <= code <= 0x27BF or 0x2B00 <= code <= 0x2BFF or code in (0xFE0F, 0xFE0E, 0x200D) or 0x1F3FB <= code <= 0x1F3FF


def pdf_safe_text(text: str) -> str:
  """Spaces and dashes to ASCII, invisible characters and emoji dropped, anything else unrepresentable as '?' (a
  lost glyph visible instead of silent). The embedded original keeps the exact text."""
  out: list[str] = []
  for ch in text:
    code = ord(ch)
    if ch == "\n":
      out.append(ch)
    elif ch == "\t":
      out.append("    ")
    elif code in (0x200B, 0x200C, 0x200E, 0x200F, 0x2060, 0xFEFF, 0xAD):
      continue
    elif _is_winansi(code):
      out.append(ch)
    elif 0x2000 <= code <= 0x200A or code in (0x202F, 0x205F, 0x3000):
      out.append(" ")
    elif code in (0x2212, 0x2010, 0x2011, 0x2015):
      out.append("-")
    elif _is_dropped_symbol(code) or code < 0x20:
      continue
    else:
      out.append("?")
  return "".join(out)


# ── Model ────────────────────────────────────────────────────────────────────────────────────────────────────────


def _format_received_at(iso: str | None) -> str:
  if not iso:
    return ""
  ms = js_date_parse_ms(iso)
  if ms is None:
    return js_slice(iso, HEADER_VALUE_MAX)
  local = datetime.fromtimestamp(ms / 1000, UTC).astimezone(_STOCKHOLM)
  return local.strftime("%Y-%m-%d %H:%M")


def _header_value(value: str | None) -> str:
  return js_slice(pdf_safe_text(js_trim(_WS.sub(" ", value or ""))), HEADER_VALUE_MAX)


def build_email_body_underlag_model(input_: dict[str, Any], *, require_substantive: bool = False) -> dict[str, Any] | None:
  """The render model, or None when the mail has no body worth archiving. `require_substantive` is the signature-image
  rule: a trivial note next to decoration images does not become a PDF underlag."""
  html, text = input_.get("html"), input_.get("text")
  body = email_body_to_text(html, text)
  if not body:
    return None
  if require_substantive and not is_substantive_body(body):
    return None

  safe = pdf_safe_text(body)
  truncated = _js_length(js_trim(html or "")) > MAX_RENDERED_BODY_CHARS or _js_length(js_trim(text or "")) > MAX_RENDERED_BODY_CHARS
  collapsed: list[str] = []
  for line in (_TRAILING_WS.sub("", ln) for ln in safe.split("\n")):
    if line == "" and collapsed and collapsed[-1] == "":
      continue
    collapsed.append(line)

  originals: list[dict[str, Any]] = []
  if html and js_trim(html):
    originals.append({"name": "original.html", "mimeType": "text/html", "bytes": html.encode("utf-8")})
  if text and js_trim(text):
    originals.append({"name": "original.txt", "mimeType": "text/plain", "bytes": text.encode("utf-8")})

  to = input_.get("to")
  to_text = ", ".join(to) if isinstance(to, list) else (to or "")
  return {
    "from": _header_value(input_.get("from")),
    "to": _header_value(to_text),
    "subject": _header_value(input_.get("subject")) or "(inget ämne)",
    "receivedAt": _format_received_at(input_.get("receivedAt")),
    "messageId": _header_value(input_.get("messageId")),
    "lines": collapsed,
    "truncated": truncated,
    "originals": originals,
  }


def email_body_underlag_filename(subject: str | None) -> str:
  """Slashes are folded first: sanitise_filename takes the basename."""
  flat = re.sub(r"[\\/]+", " ", subject or "")
  return f"mail-{sanitise_filename(flat, 'meddelande')}.pdf"


def _render(model: dict[str, Any], generated_at: str, stamp: datetime) -> bytes:
  from weasyprint import HTML, Attachment

  html = render_html(
    "email_body_underlag.html",
    {
      "title": model["subject"],
      "message_id": model["messageId"],
      "generated_at": generated_at,
      "headers": [
        ("Från", model["from"]),
        ("Till", model["to"]),
        ("Ämne", model["subject"]),
        ("Mottaget", model["receivedAt"]),
        ("Message-ID", model["messageId"]),
      ],
      "lines": model["lines"],
      "truncated": model["truncated"],
    },
    (TEMPLATES,),
  )
  attachments = [
    Attachment(
      file_obj=io.BytesIO(original["bytes"]),
      name=original["name"],
      description=f"Mottaget e-postmeddelande i ursprunglig form (Message-ID: {model['messageId'] or 'saknas'})",
      created=stamp,
      modified=stamp,
    )
    for original in model["originals"]
  ]
  return HTML(string=html, base_url=PDF_DIR.as_uri() + "/").write_pdf(attachments=attachments, finisher=_link_originals_as_source)


def _link_originals_as_source(_document: Any, pdf: Any) -> None:
  """pdf-lib's attach(..., afRelationship: Source): each embedded file's Filespec gets /AFRelationship /Source and is
  listed in the catalog's /AF array. WeasyPrint writes both only for its PDF/A variants, so the finisher does it.
  It also sets the Document's producer, which WeasyPrint would otherwise name itself."""
  import pydyf

  pdf.info["Producer"] = pydyf.String("Fortknox")
  filespecs = [obj for obj in pdf.objects if isinstance(obj, dict) and obj.get("Type") == "/Filespec" and "EF" in obj]
  for filespec in filespecs:
    filespec["AFRelationship"] = "/Source"
  if filespecs:
    pdf.catalog["AF"] = pydyf.Array(filespec.reference for filespec in filespecs)


async def render_email_body_underlag(input_: dict[str, Any], *, require_substantive: bool = False, generated_at: str | None = None) -> dict[str, Any] | None:
  """The body as a PDF with the received parts embedded, as `{name, buffer, type}`; None when there is no body."""
  model = build_email_body_underlag_model(input_, require_substantive=require_substantive)
  if model is None:
    return None
  generated = generated_at if generated_at is not None else today_iso_stockholm()
  received_ms = js_date_parse_ms(input_["receivedAt"]) if input_.get("receivedAt") else None
  stamp = datetime.fromtimestamp(received_ms / 1000, UTC) if received_ms is not None else datetime.now(UTC)
  buffer = await anyio.to_thread.run_sync(lambda: _render(model, generated, stamp))
  return {"name": email_body_underlag_filename(input_.get("subject")), "buffer": buffer, "type": "application/pdf"}
