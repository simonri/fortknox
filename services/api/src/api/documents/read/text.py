"""Plain text and HTML bodies (mail underlag). HTML is reduced to its text (port of
src/lib/documents/read/text.ts)."""

import re

from api.common.js_error import js_record_get
from api.common.zod import js_trim
from api.documents.html_markup import js_ascii_i, replace_blocks, replace_up_to_last_closer
from api.documents.read.types import ReadPage


def read_text_document(data: bytes, mime_type: str) -> list[ReadPage]:
  # Buffer.toString('utf8') replaces each invalid sequence with U+FFFD.
  raw = data.decode("utf-8", errors="replace")
  is_html = mime_type in ("text/html", "application/xhtml+xml")
  text = js_trim(html_to_text(raw) if is_html else raw)
  if not text:
    return []
  return [ReadPage(page_no=1, text=text, reader="html" if is_html else "text", has_text_layer=True)]


# Named entities common in Swedish business mail; any other entity stays as written.
NAMED_ENTITIES: dict[str, str] = {
  "nbsp": " ",
  "amp": "&",
  "lt": "<",
  "gt": ">",
  "quot": '"',
  "apos": "'",
  "aring": "å",
  "auml": "ä",
  "ouml": "ö",
  "Aring": "Å",
  "Auml": "Ä",
  "Ouml": "Ö",
  "eacute": "é",
  "Eacute": "É",
}

_COMMENT_RE = re.compile(r"<!--[\s\S]*?--!?>")
_COMMENT_CLOSER_RE = re.compile(r"--!?>")
_BLOCK_END_RE = js_ascii_i(r"<br\b[^>]*>|<\/(?:p|div|li|tr|h[1-6]|table|section|article)\s*>")
_TAG_RE = re.compile(r"<[^>]*>")
_SPACES_RE = re.compile("[ \t\u00a0]+")
_BLANK_LINES_RE = re.compile(r"\n{3,}")
_ENTITY_RE = re.compile(r"&(?:#([0-9]{1,7})|#[xX]([0-9a-fA-F]{1,6})|([a-zA-Z]+));")


def html_to_text(html: str) -> str:
  """The words of an HTML body as plain text, for search and model reading; the result is never rendered as HTML.
  Script and style bodies and comments are dropped whatever their end tags look like, block ends become line breaks,
  and entities are decoded in one pass so an escaped ampersand is never decoded twice."""
  # Markup that is never closed is read in time that grows with the body (api.documents.html_markup).
  without_scripts = replace_blocks(html, ["script"], "attributes", " ")
  without_styles = replace_blocks(without_scripts, ["style"], "attributes", " ")
  without_comments = replace_up_to_last_closer(without_styles, _COMMENT_RE, " ", _COMMENT_CLOSER_RE)
  with_breaks = replace_up_to_last_closer(without_comments, _BLOCK_END_RE, "\n", ">")
  without_tags = replace_up_to_last_closer(with_breaks, _TAG_RE, " ", ">")
  collapsed = _SPACES_RE.sub(" ", _decode_entities(without_tags))
  joined = "\n".join(js_trim(line) for line in collapsed.split("\n"))
  return js_trim(_BLANK_LINES_RE.sub("\n\n", joined))


def _decode_entity(match: re.Match[str]) -> str:
  entity, decimal, hexa, name = match.group(0), match.group(1), match.group(2), match.group(3)
  if name:
    # `NAMED_ENTITIES[name] ?? entity`: a name Object.prototype answers (constructor, toString, ...) becomes that
    # member's String(), as in the TS.
    value = js_record_get(NAMED_ENTITIES, name)
    return entity if value is None else value
  code = int(decimal) if decimal else int(hexa or "0", 16)
  if not (0 < code <= 0x10FFFF):
    return entity
  # String.fromCodePoint of a lone surrogate is that code unit.
  return chr(code)


def _decode_entities(text: str) -> str:
  return _ENTITY_RE.sub(_decode_entity, text)
