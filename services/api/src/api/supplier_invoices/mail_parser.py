"""mailparser 3.9.32's simpleParser, as far as the invoice inbox webhook reads a forwarded mail (purchasing.api.02):
the from/to address text, subject, date, message id, the derived html and text, and the attachments.

The MIME tree comes from the stdlib `email` package (policy=default); what mailparser decides on top of mailsplit is
ported here:

- body vs attachment (createNode): a text/plain, text/html or message/delivery-status part without an attachment
  disposition is body, every other leaf is an attachment, inline images and message/rfc822 parts included;
- an application/octet-stream attachment with a filename is typed from the extension (libmime detectMimeType);
- the body text: each part's charset decoded, format=flowed unfolded (libmime decodeFlowed), line endings normalised;
  getTextContent joins the text parts with "\\n" and the html parts with "<br/>\\n", turns an html part into text
  (html-to-text) when it sits beside a text part outside an alternative or is the mail's root, and a text part into
  html (textToHtml) when an html part exists outside an alternative;
- the headers mailparser reads from the raw values: From/To through nodemailer's addressparser (comments as names,
  loose addresses; mail_addressparser), Subject and Message-ID through libmime's decodeWords, Content-Type as written;
- charsets through libmime's normalizeCharset (iso-8859-1, latin1 and us-ascii are windows-1252) and iconv-lite's
  single-byte tables (mail_tables, generated from both);
- only base64 and quoted-printable bodies are decoded; any other transfer encoding is passed through as written;
- the address text quotes display names ('"Spotify" <no-reply@spotify.com>').

textToHtml does not linkify URLs (linkify-it is not ported; docs/port/FOLLOWUPS.md).
"""

import base64
import codecs
import email
import quopri
import re
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage
from typing import Any

from api.common.js_regex import js_re
from api.common.pdf.number_text import js_date_parse_ms
from api.supplier_invoices.mail_addressparser import addressparser
from api.supplier_invoices.mail_html_to_text import html_to_text
from api.supplier_invoices.mail_tables import HE_ENCODE_MAP, HE_ENCODE_NON_ASCII, ICONV_SBCS, LIBMIME_CHARSETS, LIBMIME_EXTENSION_TYPES

_TEXT_TYPES = ("text/plain", "text/html", "message/delivery-status")


def _utf16_units(value: str) -> str:
  if value.isascii():
    return value
  return "".join(ch if ord(ch) < 0x10000 else chr(0xD800 + ((ord(ch) - 0x10000) >> 10)) + chr(0xDC00 + ((ord(ch) - 0x10000) & 0x3FF)) for ch in value)


def _from_utf16_units(value: str) -> str:
  return value.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


_HE_MAP = {_utf16_units(key): name for key, name in HE_ENCODE_MAP.items()}
_HE_NON_ASCII = re.compile(HE_ENCODE_NON_ASCII)
_HE_ESCAPE = re.compile("[\"&'<>`]")
_HE_ASTRAL = re.compile("[\ud800-\udbff][\udc00-\udfff]")
_HE_BMP = re.compile("[\x01-\t\x0b\x0c\x0e-\x1f\x7f\x81\x8d\x8f\x90\x9d\xa0-\uffff]")


def detect_mime_type(filename: str) -> str:
  """libmime detectMimeType: the type of a file name's last extension, application/octet-stream when unknown."""
  extension = re.sub(r"^\.", "", re.sub(f"[{_JS_WS}]", "", filename.lower())).split(".")[-1]
  return LIBMIME_EXTENSION_TYPES.get(extension, "application/octet-stream")


def he_encode(value: str, named: bool = True) -> str:
  """he.encode(str, { useNamedReferences: named })."""
  units = _utf16_units(value)
  if named:
    units = _HE_ESCAPE.sub(lambda m: "&" + _HE_MAP.get(m.group(0), "undefined") + ";", units)
    units = units.replace("&gt;\u20d2", "&nvgt;").replace("&lt;\u20d2", "&nvlt;")
    units = _HE_NON_ASCII.sub(lambda m: "&" + _HE_MAP.get(m.group(0), "undefined") + ";", units)
  else:
    units = _HE_ESCAPE.sub(lambda m: f"&#x{ord(m.group(0)):X};", units)

  def astral(match: re.Match[str]) -> str:
    high, low = ord(match.group(0)[0]), ord(match.group(0)[1])
    return f"&#x{((high - 0xD800) * 0x400 + low - 0xDC00 + 0x10000):X};"

  units = _HE_ASTRAL.sub(astral, units)
  units = _HE_BMP.sub(lambda m: f"&#x{ord(m.group(0)):X};", units)
  return _from_utf16_units(units)


def text_to_html(value: str) -> str:
  """mailparser textToHtml, without the linkify step: encoded, trailing blanks trimmed, blank-line runs become
  paragraphs and single newlines <br/>."""
  encoded = he_encode(value)
  text = _js_trim(re.sub(r"\r?\n", "\n", encoded))
  text = _js_trim(re.sub("(^|[^ \t])[ \t]+(?=[\n\r\u2028\u2029]|\\Z)", r"\1", text))
  text = _js_trim(re.sub(r"\n\n+", "</p><p>", text))
  return "<p>" + text.replace("\n", "<br/>") + "</p>"


_JS_WS = "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"


def _js_trim(value: str) -> str:
  return value.strip(_JS_WS)


def decode_flowed(value: str, del_sp: bool) -> str:
  """libmime decodeFlowed: soft line breaks (a line ending in a space) joined, the "-- " signature line kept, space
  stuffing removed."""
  result: list[str] = []
  parts: list[str] | None = None
  for line in re.split(r"\r?\n", value):
    last = parts[-1] if parts else ""
    is_soft_break = last.endswith(" ") and not (parts is not None and "".join(parts) == "-- ")
    if is_soft_break and parts is not None:
      if del_sp:
        parts.pop()
        if last[:-1]:
          parts.append(last[:-1])
      if line:
        parts.append(line)
    else:
      if parts is not None:
        result.append("".join(parts))
      parts = [line] if line else []
  if parts:
    result.append("".join(parts))
  # JS multiline ^ also follows a lone \r.
  return re.sub(r"(?m)^ |(?<=\r) ", "", "\n".join(result))


def _raw8(value: str) -> str:
  """Raw 8-bit header bytes, which the stdlib keeps as surrogate escapes, read as UTF-8 as libmime does."""
  return value.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def normalize_charset(label: str | None) -> str:
  """libmime's normalizeCharset: a charset label as the canonical name its table (or its rewrite rules) gives."""
  charset = _js_trim((label or "UTF-8").lower())
  if LIBMIME_CHARSETS.get(charset):
    return LIBMIME_CHARSETS[charset]
  charset = re.sub(r"^utf[-_]?([0-9]+)", r"utf-\1", charset, count=1)
  charset = re.sub(r"^(?:us[-_]?)ascii", "windows-1252", charset, count=1)
  charset = re.sub(r"^win(?:dows)?[-_]?([0-9]+)", r"windows-\1", charset, count=1)
  charset = re.sub(r"^(?:latin|iso[-_]?8859)?[-_]?([0-9]+)", r"iso-8859-\1", charset, count=1)
  charset = re.sub(r"^l[-_]?([0-9]+)", r"iso-8859-\1", charset, count=1)
  if LIBMIME_CHARSETS.get(charset):
    return LIBMIME_CHARSETS[charset]
  return charset.upper()


def _iconv_decode(data: bytes, name: str) -> str:
  """iconv-lite's decode: its single-byte tables where it has one, else the codec Python has under the name (a
  LookupError for a charset neither knows)."""
  table = ICONV_SBCS.get(re.sub(r"[^0-9a-z]", "", name.lower()))
  if table is not None:
    return "".join(table[b] for b in data)
  if re.match(r"^jis|^iso-?2022-?jp", name, re.IGNORECASE):
    name = "iso2022_jp"
  return codecs.decode(data, name, "replace")


def charset_decode(data: bytes, charset: str | None) -> str:
  """libmime's charset.decode: UTF-8 for ascii/utf-8/7bit, iconv-lite otherwise, UTF-8 when that fails."""
  name = normalize_charset(charset or "UTF-8")
  if re.search(r"^(us-)?ascii|utf-8|7bit$", name, re.IGNORECASE):
    return data.decode("utf-8", "replace")
  try:
    return _iconv_decode(data, name)
  except (LookupError, ValueError):
    return data.decode("utf-8", "replace")


_B64_VALUES = {c: i for i, c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/")} | {"-": 62, "_": 63}


def _node_base64(value: str) -> bytes:
  """Buffer.from(value, 'base64'): standard or URL alphabet, anything else skipped, decoding stops at the first '='."""
  values: list[int] = []
  for ch in value:
    if ch == "=":
      break
    number = _B64_VALUES.get(ch)
    if number is not None:
      values.append(number)
  out = bytearray()
  for i in range(0, len(values) - 3, 4):
    n = values[i] << 18 | values[i + 1] << 12 | values[i + 2] << 6 | values[i + 3]
    out += bytes((n >> 16 & 0xFF, n >> 8 & 0xFF, n & 0xFF))
  rest = values[len(values) - len(values) % 4 :]
  if len(rest) >= 2:
    n = rest[0] << 18 | rest[1] << 12 | (rest[2] << 6 if len(rest) == 3 else 0)
    out.append(n >> 16 & 0xFF)
    if len(rest) == 3:
      out.append(n >> 8 & 0xFF)
  return bytes(out)


def _libbase64_decode(value: str) -> bytes:
  """libbase64's decode: input made of several padded segments is decoded segment by segment."""
  pad = value.find("=")
  if pad >= 0 and re.search(r"[a-zA-Z0-9+/\-_]", value[pad:]):
    return b"".join(_node_base64(segment) for segment in re.split(r"=+", value) if segment)
  return _node_base64(value)


def _hex(c: int) -> bool:
  return 0x30 <= c <= 0x39 or 0x61 <= c <= 0x66 or 0x41 <= c <= 0x46


_Q_SPLIT = js_re(r"=\s+([0-9a-fA-F])")
_Q_SPACE = js_re(r"[_\s]")


def _decode_word(charset: str, encoding: str, text: str) -> str:
  """libmime's decodeWord: one encoded-word's payload (Q or B) in its charset (an RFC 2231 language tag ignored)."""
  split = charset.find("*")
  if split >= 0:
    charset = charset[:split]
  charset = normalize_charset(charset)
  encoding = encoding.upper()
  if encoding == "Q":
    raw = _Q_SPACE.sub(" ", _Q_SPLIT.sub(r"=\1", text)).encode("utf-8", "surrogatepass")
    data = bytearray()
    i = 0
    while i < len(raw):
      c = raw[i]
      if i <= len(raw) - 2 and c == 0x3D and i + 2 < len(raw) and _hex(raw[i + 1]) and _hex(raw[i + 2]):
        data.append(int(raw[i + 1 : i + 3], 16))
        i += 3
        continue
      data.append(c)
      i += 1
    payload = bytes(data)
  elif encoding == "B":
    payload = _libbase64_decode(text)
  else:
    payload = text.encode("utf-8", "surrogatepass")
  return charset_decode(payload, charset)


_B_JOIN = js_re(r"(=\?([^?]+)\?[Bb]\?[^?]*\?=)\s*(?==\?([^?]+)\?[Bb]\?[^?]*\?=)")
_Q_JOIN = js_re(r"(=\?([^?]+)\?[Qq]\?[^?]*\?=)\s*(?==\?([^?]+)\?[Qq]\?[^?]*\?=)")
_JOINER = "__\x00JOIN\x00__"
_JOINED = re.compile(r"(\?=)?__\x00JOIN\x00__(=\?([^?]+)\?[QqBb]\?)?")
_WORD_GAP = js_re(r"(=\?[^?]+\?[QqBb]\?[^?]*\?=)\s+(?==\?[^?]+\?[QqBb]\?[^?]*\?=)")
_WORD = js_re(r"=\?([\w_\-*]+)\?([QqBb])\?([^?]*)\?=")


def decode_words(value: str | None) -> str:
  """libmime's decodeWords: adjacent encoded-words in one charset joined, then every word decoded."""

  def mark(match: re.Match[str]) -> str:
    if normalize_charset(match.group(2) or "") == normalize_charset(match.group(3) or ""):
      return match.group(1) + _JOINER
    return match.group(0)

  out = _B_JOIN.sub(mark, value or "")
  out = _Q_JOIN.sub(mark, out)
  out = _JOINED.sub("", out)
  out = _WORD_GAP.sub(r"\1", out)
  return _WORD.sub(lambda m: _decode_word(m.group(1), m.group(2), m.group(3)), out)


type _Address = tuple[str, str, "list[_Address] | None"]

_B_NAME_ONLY = re.compile(r"^(=\?([^?]+)\?[Bb]\?[^?]*\?=)(\s*=\?([^?]+)\?[Bb]\?[^?]*\?=)*$")
_ENCODED_IN_ADDRESS = re.compile(r"[=]\?[^?]+\?[BbQq]\?[^?]*\?[=]")
_SIMPLE_ADDRESS = js_re(r"^[^\s@]+@[^\s@]+$")


def _has_bracketed_address(value: str) -> bool:
  start = -1
  at = -1
  for i, chr_ in enumerate(value):
    if chr_ == "<":
      start = i
      at = -1
    elif chr_ == ">":
      if start >= 0 and at >= 0 and at < i - 1:
        return True
      start = -1
      at = -1
    elif chr_ == "@" and start >= 0 and at < 0 and i > start + 1:
      at = i
  return False


def _punycode_domain(address: str) -> str:
  at = address.rfind("@")
  labels = address[at + 1 :].split(".")
  try:
    decoded = [label[4:].encode("ascii").decode("punycode") if label.lower().startswith("xn--") else label for label in labels]
  except (UnicodeError, ValueError):
    return address
  return address[: at + 1] + ".".join(decoded)


def _decode_addresses(addresses: list[dict[str, Any]]) -> None:
  """mailparser's decodeAddresses: names decoded, a name made only of B-words re-parsed when it holds a bracketed
  address, encoded-words refused in the address, punycode domains shown in Unicode."""
  processed: set[int] = set()
  i = 0
  while i < len(addresses):
    address = addresses[i]
    address["name"] = _js_trim(str(address.get("name") or ""))
    if not address.get("address") and _B_NAME_ONLY.search(address["name"]) and id(address) not in processed:
      decoded = decode_words(address["name"])
      if _has_bracketed_address(decoded):
        for entry in addressparser(decoded):
          processed.add(id(entry))
          addresses.append(entry)
        addresses.pop(i)
        continue
      address["name"] = decoded
      i += 1
      continue
    if address["name"]:
      address["name"] = decode_words(address["name"])
    if address.get("address") and _ENCODED_IN_ADDRESS.search(address["address"]):
      decoded_address = decode_words(address["address"])
      address["address"] = decoded_address if _SIMPLE_ADDRESS.search(decoded_address) and "=?" not in decoded_address else ""
    if re.search(r"@xn--", address.get("address") or ""):
      address["address"] = _punycode_domain(address["address"])
    if address.get("group") is not None:
      _decode_addresses(address["group"])
    i += 1


def _as_tuples(addresses: list[dict[str, Any]]) -> list[_Address]:
  return [(entry.get("name") or "", entry.get("address") or "", _as_tuples(entry["group"]) if entry.get("group") is not None else None) for entry in addresses]


def _addresses(value: str) -> list[_Address]:
  """An address header's raw value as mailparser reads it: addressparser, then decodeAddresses."""
  parsed = addressparser(value)
  _decode_addresses(parsed)
  return _as_tuples(parsed)


def _addresses_text(addresses: list[_Address]) -> str:
  """getAddressesText: '"Name" <address>', a bare address without a name, a group as '"Name": members;'."""

  def one(address: _Address) -> str:
    name, addr, group = address
    out = (f'"{name}"' + (": " if group is not None else "")) if name else ""
    if addr:
      out += f" <{addr}>" if name else addr
    if group is not None:
      out += _addresses_text(group) + ";"
    return out

  return ", ".join(one(address) for address in addresses)


def _addresses_html(addresses: list[_Address]) -> str:
  """getAddressesHTML."""

  def one(address: _Address) -> str:
    name, addr, group = address
    out = '<span class="mp_address_group">'
    if name:
      out += '<span class="mp_address_name">' + he_encode(name, named=False) + (": " if group is not None else "") + "</span>"
    if addr:
      link = '<a href="mailto:' + he_encode(addr, named=False) + '" class="mp_address_email">' + he_encode(addr, named=False) + "</a>"
      out += " &lt;" + link + "&gt;" if name else link
    if group is not None:
      out += _addresses_html(group) + ";"
    return out + "</span>"

  return ", ".join(one(address) for address in addresses)


def _raw_values(part: EmailMessage, name: str) -> list[str]:
  """Every value of a header as written (unfolded, trimmed, raw 8-bit bytes read as UTF-8), as libmime's
  decodeHeader hands them to mailparser."""
  key = name.lower()
  return [_js_trim(_raw8(re.sub(r"(?:\r?\n|\r)[ \t]*", " ", str(value)))) for header, value in part.raw_items() if header.lower() == key]


def _last(part: EmailMessage, name: str) -> str | None:
  values = _raw_values(part, name)
  return values[-1] if values else None


def _content_type(part: EmailMessage) -> str:
  """The node's content type as mailsplit reads it: the header's value before any parameter, lowercased; the
  stdlib's default when the part has none."""
  raw = _last(part, "Content-Type")
  if raw is None:
    return part.get_content_type()
  return _js_trim(raw.split(";", 1)[0]).lower()


_STDLIB_DECODED = ("base64", "quoted-printable", "x-uuencode", "uuencode", "uue", "x-uue")


def _decoded_body(part: EmailMessage) -> bytes:
  """createNode: only base64 and quoted-printable are decoded, every other encoding is 'binary' (the body as
  written). The stdlib also decodes uuencode, so those bodies are read undecoded; and it parses a
  message/delivery-status body into header blocks, which are put back as they were."""
  payload = part.get_payload()
  if isinstance(payload, list):
    blocks = ["\r\n".join(f"{name}: {value}" for name, value in block.raw_items()) for block in payload if isinstance(block, EmailMessage)]
    return "\r\n\r\n".join(blocks).encode("ascii", "surrogateescape")
  encoding = _js_trim(str(_last(part, "Content-Transfer-Encoding") or "")).lower()
  if encoding in _STDLIB_DECODED[2:]:
    try:
      return str(payload).encode("ascii", "surrogateescape")
    except UnicodeEncodeError:
      return str(payload).encode("utf-8")
  decoded = part.get_payload(decode=True)
  return decoded if isinstance(decoded, bytes) else b""


def _text_content(part: EmailMessage) -> str:
  data = _decoded_body(part)
  if str(part.get_param("format") or "").lower().strip() == "flowed":
    del_sp = str(part.get_param("delsp") or "").lower().strip() == "yes"
    data = decode_flowed(data.decode("latin-1"), del_sp).encode("latin-1")
  charset = part.get_content_charset() or "utf-8"
  text: str
  if re.sub(r"[^a-z0-9]+", "", charset.lower()) in ("ascii", "usascii", "utf8"):
    text = data.decode("utf-8", "replace")
  else:
    # mailparser's decodeStream: the label through libmime's normalizeCharset, then iconv-lite.
    try:
      text = _iconv_decode(data, normalize_charset(charset))
    except (LookupError, ValueError):
      text = data.decode("utf-8", "replace")
  return re.sub(r"\r?\n", "\n", text)


def _inner_message(part: EmailMessage) -> EmailMessage | None:
  payload = part.get_payload()
  inner = payload[0] if isinstance(payload, list) and payload else None
  return inner if isinstance(inner, EmailMessage) else None


def _attachment_content(part: EmailMessage, linesep: str) -> bytes:
  if part.get_content_type() == "message/rfc822":
    # mailparser hands over the nested message's own bytes: re-serialised here with the mail's line endings.
    inner = _inner_message(part)
    if inner is None:
      return b""
    serialized = inner.as_bytes(policy=policy.default.clone(linesep=linesep))
    encoding = str(part.get("Content-Transfer-Encoding") or "").lower().strip()
    if encoding in ("base64", "quoted-printable"):
      # The stdlib parsed the still-encoded text as a headerless message: decode it as mailparser's decoder does.
      if not inner.keys():
        serialized = serialized.removeprefix(linesep.encode())
      return base64.b64decode(re.sub(rb"[^A-Za-z0-9+/]", b"", serialized) + b"==") if encoding == "base64" else quopri.decodestring(serialized)
    return serialized
  return _decoded_body(part)


def _raw_date(part: EmailMessage) -> str | None:
  """The last Date header as written (unfolded): the stdlib's DateHeader string is its own reformatting."""
  values = [value for name, value in part.raw_items() if name.lower() == "date"]
  return _raw8(re.sub(r"\r?\n(?=[ \t])", "", str(values[-1]))).strip() if values else None


def _date(value: str) -> datetime:
  """new Date(value) (V8's parser, the server zone UTC), and the parse time when it is invalid, as mailparser does."""
  ms = js_date_parse_ms(value)
  return datetime.fromtimestamp(ms / 1000, UTC) if ms is not None else datetime.now(UTC)


def _utc_string(value: datetime) -> str:
  """Date.prototype.toUTCString."""
  if value.tzinfo is None:
    value = value.replace(tzinfo=UTC)
  return value.astimezone(UTC).strftime("%a, %d %b %Y %H:%M:%S GMT")


_META_KEYS = ("From", "Subject", "Date", "To", "Cc", "Bcc")
_ADDRESS_KEYS = ("From", "To", "Cc", "Bcc")


def _meta(part: EmailMessage) -> list[tuple[str, Any]]:
  """The header block mailparser shows above a forwarded message's content: the last value of each header."""
  entries: list[tuple[str, Any]] = []
  for key in _META_KEYS:
    header = _raw_date(part) if key == "Date" else _last(part, key)
    if header is None:
      continue
    if key in _ADDRESS_KEYS:
      entries.append((key, _addresses(header)))
    elif key == "Date":
      entries.append((key, _date(header)))
    else:
      subject = decode_words(header)
      if subject:
        entries.append((key, subject))
  return entries


def _meta_text(entries: list[tuple[str, Any]]) -> str:
  lines = []
  for key, value in entries:
    if key in _ADDRESS_KEYS:
      value = _addresses_text(value)
    elif key == "Date":
      value = _utc_string(value)
    lines.append(f"{key}: {value}")
  return "\n" + "\n".join(lines) + "\n"


def _meta_html(entries: list[tuple[str, Any]]) -> str:
  rows = []
  for key, value in entries:
    if key in _ADDRESS_KEYS:
      value = _addresses_html(value)
    elif key == "Date":
      value = _utc_string(value)
    else:
      value = "<strong>" + he_encode(value, named=False) + "</strong>"
    rows.append('<tr><td class="mp_head_key">' + he_encode(key, named=False) + ':</td><td class="mp_head_value">' + value + "<td></tr>")
  return '<table class="mp_head">' + "\n".join(rows) + "<table>"


_CID_LINK = re.compile("(?<![A-Za-z0-9_])cid:([^'\"" + _JS_WS + "]{1,256})")
_IMAGE_TYPE = re.compile(r"^image/[A-Za-z0-9_]+\Z", re.IGNORECASE)
MAX_INLINED_IMAGES_SIZE = 20 * 1024 * 1024


def _update_image_links(html: str, attachments: list[dict[str, Any]]) -> str:
  """simpleParser's updateImageLinks: a cid: reference to an image attachment becomes its data: URL, up to 20 MB of
  URLs in all."""
  urls: dict[str, str] = {}
  for match in _CID_LINK.finditer(html):
    cid = match.group(1)
    if cid in urls:
      continue
    for attachment in attachments:
      if attachment["cid"] == cid and _IMAGE_TYPE.match(attachment["contentType"]):
        urls[cid] = "data:" + attachment["contentType"] + ";base64," + base64.b64encode(attachment["content"]).decode("ascii")
        break
  inlined = 0

  def replace(match: re.Match[str]) -> str:
    nonlocal inlined
    url = urls.get(match.group(1))
    if not url or inlined + len(url) > MAX_INLINED_IMAGES_SIZE:
      return match.group(0)
    inlined += len(url)
    return url

  return _CID_LINK.sub(replace, html) if urls else html


def parse_eml(raw: bytes) -> dict[str, Any]:
  msg = email.message_from_bytes(raw, policy=policy.default)
  assert isinstance(msg, EmailMessage)
  linesep = "\r\n" if b"\r\n" in raw else "\n"
  attachments: list[dict[str, Any]] = []
  # getTextContent's walk, in tree order: a forwarded message's header block, or a body part's
  # (content type, text content, alternative ancestor, is root).
  body_nodes: list[tuple[str, Any, bool, bool]] = []
  has_text = False
  has_html = False

  def visit(part: EmailMessage, alternative: bool, is_root: bool, show_meta: bool = False, related: bool = False) -> None:
    nonlocal has_text, has_html
    if show_meta:
      body_nodes.append(("meta", _meta(part), alternative, False))
    content_type = _content_type(part)
    if part.get_content_maintype() == "multipart" and isinstance(part.get_payload(), list):
      for child in part.iter_parts():
        assert isinstance(child, EmailMessage)
        visit(child, alternative or content_type == "multipart/alternative", False, related=related or content_type == "multipart/related")
      return
    raw_disposition = part.get_content_disposition()
    if content_type == "message/rfc822" and raw_disposition == "inline":
      # mailsplit parses an inline forwarded message in place: its parts are this mail's parts.
      encoding = str(part.get("Content-Transfer-Encoding") or "").lower().strip()
      inner = _inner_message(part)
      if encoding in ("", "7bit", "8bit", "binary") and inner is not None:
        visit(inner, alternative, False, show_meta=True, related=related)
        return
    disposition = raw_disposition
    if disposition and disposition not in ("attachment", "inline"):
      disposition = "attachment"
    node_disposition = "attachment" if not disposition and content_type not in _TEXT_TYPES else (disposition or "inline")
    if content_type not in _TEXT_TYPES or node_disposition != "inline":
      raw_filename = part.get_filename()
      filename = _raw8(raw_filename) if raw_filename is not None else None
      attachment_type = content_type
      if content_type == "application/octet-stream" and filename:
        attachment_type = detect_mime_type(filename)
      content = _attachment_content(part, linesep)
      content_id_header = part.get("Content-ID")
      content_id = str(content_id_header) if content_id_header is not None else None
      attachments.append(
        {
          "contentType": attachment_type,
          "contentDisposition": raw_disposition,
          "contentId": content_id,
          "cid": re.sub(r"^<|>\Z", "", content_id.strip()).strip() if content_id is not None else None,
          # mailparser's "embedded in the body": a content id somewhere inside a multipart/related.
          "related": content_id is not None and related,
          "size": len(content),
          "filename": filename,
          "content": content,
        }
      )
      return
    if content_type == "text/html":
      has_html = True
    else:
      has_text = True
    body_nodes.append((content_type, _text_content(part), alternative, is_root))

  visit(msg, False, True)

  text: list[str] = []
  html: list[str] = []
  for kind, content, alternative, is_root in body_nodes:
    if kind == "meta":
      if has_html:
        html.append(_meta_html(content))
      if has_text:
        text.append(_meta_text(content))
      continue
    if not content:
      continue
    if kind == "text/html":
      if (not alternative and has_text) or (is_root and not has_text):
        text.append(html_to_text(content))
      html.append(content)
    else:
      text.append(content)
      if not alternative and has_html:
        html.append(text_to_html(content))

  date_header = _raw_date(msg)
  to_headers = _raw_values(msg, "To")
  from_header = _last(msg, "From")
  subject = _last(msg, "Subject")
  message_id = _last(msg, "Message-ID")
  return {
    "from": _addresses_text(_addresses(from_header)) if from_header is not None else None,
    # TS: an array (several To headers) joined with ", ".
    "to": ", ".join(_addresses_text(_addresses(h)) for h in to_headers) if to_headers else None,
    "subject": decode_words(subject) if subject is not None else None,
    "date": _date(date_header) if date_header is not None else None,
    "messageId": _message_id(decode_words(message_id)) if message_id is not None else None,
    "html": _update_image_links("<br/>\n".join(html), attachments) if html else None,
    "text": "\n".join(text) if text else None,
    "attachments": attachments,
  }


def _message_id(value: str) -> str | None:
  """ensureMessageIDFormat: angle brackets added where missing."""
  value = value.strip()
  if not value:
    return None
  if not value.startswith("<"):
    value = "<" + value
  if not value.endswith(">"):
    value += ">"
  return value
