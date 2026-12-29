"""Reading ISO 20022 XML (camt.053 statements, camt.054 notifications) with no XML dependency: the lookups the parsers
need, by element name (port of src/lib/import/shared/iso20022-xml.ts).

The readers are textual. An element is found by its exact name and its first closing tag, so a name that nests inside
itself (<Id> inside <Id>) is never asked for directly: ask for the unambiguous parent first (<Othr>, <OrgId>) and read the
child inside it."""

import re
from typing import TypedDict

from api.common.dates import bank_booking_day
from api.common.js_regex import js_re
from api.common.zod import js_trim

_PREFIX = js_re(r"<(\/?)[A-Za-z_][\w.-]*:(?=[A-Za-z_])")


def strip_namespace_prefixes(xml: str) -> str:
  """stripNamespacePrefixes: <ns2:Ntry> as <Ntry>. Attributes such as xmlns:ns2 are left alone; nothing reads them."""
  return _PREFIX.sub(r"<\1", xml)


_COMMENT_OR_CDATA = re.compile(r"<!--.*?-->|<!\[CDATA\[(?P<text>.*?)\]\]>|(?P<open>(?:<!--|<!\[CDATA\[).*)", re.DOTALL)


def _escape_text(text: str) -> str:
  return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def plain_xml(xml: str) -> str:
  """plainXml: the document with nothing but elements and escaped text left. A CDATA section becomes the escaped text it
  stands for and a comment is dropped, so a commented-out element is never read as one. One scan from the left, so either
  opener inside the other is part of it; from a section that never closes on, the text is left as it is written."""
  return _COMMENT_OR_CDATA.sub(lambda match: match["open"] or _escape_text(match["text"] or ""), xml)


_ENTITY = js_re(r"&(#x[0-9a-f]+|#\d+|amp|lt|gt|quot|apos);", "i")
_NAMED_ENTITIES = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'"}


def _decode_entity(match: re.Match[str]) -> str:
  entity = match[1].lower()
  if not entity.startswith("#"):
    return _NAMED_ENTITIES[entity]
  hexadecimal = entity.startswith("#x")
  digits = entity[2 if hexadecimal else 1 :].lstrip("0")
  # The highest code point has seven decimal digits.
  code_point = int(digits, 16 if hexadecimal else 10) if 0 < len(digits) <= 7 else 0
  return chr(code_point) if 0 < code_point <= 0x10FFFF else match[0]


def decode_xml_entities(text: str) -> str:
  """decodeXmlEntities: the five predefined XML entities plus numeric character references."""
  return _ENTITY.sub(_decode_entity, text)


def extract_elements(xml: str, tag: str) -> list[str]:
  """extractElements: every occurrence of an element, tags included."""
  opening, closing = js_re(rf"<{tag}(?=[\s>/])", "i"), f"</{tag}>"
  elements: list[str] = []
  at = 0
  while match := opening.search(xml, at):
    end = xml.find(closing, match.end())
    at = match.end() if end == -1 else end + len(closing)
    if end != -1:
      elements.append(xml[match.start() : at])
  return elements


def extract_all_text(xml: str, tag: str) -> list[str]:
  """extractAllText: the text of every occurrence of an element, in document order; blank ones are left out."""
  texts = (js_trim(match[1]) for match in js_re(rf"<{tag}(?:\s[^>]*)?>([^<]+)<", "i").finditer(xml))
  return [decode_xml_entities(text) for text in texts if text]


def extract_text_content(xml: str, tag: str) -> str | None:
  """extractTextContent: the text of the first occurrence with any. The name matches exactly: <Dt> never reads <DtTm>."""
  match = js_re(rf"<{tag}(?:\s[^>]*)?>([^<]+)<", "i").search(xml)
  text = js_trim(match[1]) if match else ""
  return decode_xml_entities(text) if text else None


def extract_nested_text(xml: str, parent: str, child: str) -> str | None:
  """extractNestedText: the text of an element within the first occurrence of its parent."""
  opening = js_re(rf"<{parent}(?:\s[^>]*)?>", "i").search(xml)
  closing = js_re(rf"</{parent}>", "i").search(xml, opening.end()) if opening else None
  return extract_text_content(xml[opening.end() : closing.start()], child) if opening and closing else None


class XmlAmount(TypedDict):
  value: str  # The xs:decimal text as written
  currency: str | None


def extract_amount(xml: str, tag: str = "Amt") -> XmlAmount | None:
  """extractAmount: the first occurrence of an amount element (<Amt Ccy="SEK">1234.56</Amt>, or a named sibling such as
  <RmtdAmt>). The name matches exactly."""
  match = js_re(rf"<{tag}(\s[^>]*)?>([^<]+)</{tag}>", "i").search(xml)
  value = js_trim(match[2]) if match else ""
  if not match or not value:
    return None
  currency = js_re(r"""\sCcy\s*=\s*["']([^"']+)["']""", "i").search(match[1] or "")
  return {"value": value, "currency": currency[1].upper() if currency else None}


def extract_entry_date(entry: str, parent: str) -> str | None:
  """extractEntryDate: the Swedish calendar day of <BookgDt> or <ValDt>, an ISODate in <Dt> or an ISODateTime in <DtTm>
  (bank_booking_day)."""
  return bank_booking_day(extract_nested_text(entry, parent, "Dt") or extract_nested_text(entry, parent, "DtTm"))
