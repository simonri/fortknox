"""Parity of purchasing.api.02's mail parsing with Accounted's dependencies (recorded by
docs/port/tools/parity/record_purchasing_api02.py): mailparser's simpleParser as the invoice inbox webhook reads a
forwarded eml (mail_parser.parse_eml), and html-to-text's htmlToText with its defaults (mail_html_to_text)."""

import base64
from datetime import UTC, datetime
from typing import Any

from api.supplier_invoices.mail_html_to_text import html_to_text
from api.supplier_invoices.mail_parser import parse_eml


def _as_recorded(eml_base64: str) -> dict[str, Any]:
  parsed = parse_eml(base64.b64decode(eml_base64))
  date = parsed["date"]
  return {
    "from": parsed["from"],
    "to": parsed["to"],
    "subject": parsed["subject"],
    "messageId": parsed["messageId"],
    "date": None
    if date is None
    else "now"
    if abs((date - datetime.now(UTC)).total_seconds()) < 60
    else date.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
    "html": parsed["html"],
    "text": parsed["text"],
    "attachments": [
      {
        "contentType": a["contentType"],
        "contentDisposition": a["contentDisposition"],
        "contentId": a["contentId"],
        "size": a["size"],
        "filename": a["filename"],
        "content": base64.b64encode(a["content"]).decode("ascii"),
      }
      for a in parsed["attachments"]
    ],
  }


def test_parse_eml_matches_mailparser(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(_as_recorded, parity_fixture("purchasing/parse_eml.expected.json.gz"))


def test_html_to_text_matches_html_to_text(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(html_to_text, parity_fixture("purchasing/html_to_text.expected.json.gz"))
