"""The text of the systemdokumentation and the semesterskuld against the strings Accounted's templates hand react-pdf
(docs/port/tools/parity/record_reports_document_text.py): every character in document order, but for the white space of the markup."""

import re
from html.parser import HTMLParser
from typing import Any

from api.common.js_json import to_js_value
from api.common.pdf.render import render_html
from api.reports.reskontra_pdf import TEMPLATES_DIR
from api.reports.semesterskuld_pdf import semesterskuld_pdf_context
from api.reports.systemdokumentation_pdf import systemdokumentation_pdf_context
from api.tests.parity.reports.system_facts import our_texts, systemdokumentation_report


class _Document(HTMLParser):
  def __init__(self, html: str) -> None:
    super().__init__()
    self.meta: dict[str, str] = {}
    self.text: list[str] = []
    self._skipped = False
    self.feed(html)

  def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
    values = dict(attrs)
    if tag == "meta" and values.get("name"):
      self.meta[values["name"] or ""] = values["content"] or ""
    if tag in ("title", "style"):
      self._skipped, self._tag = True, tag

  def handle_endtag(self, tag: str) -> None:
    if self._skipped:
      self._skipped = False

  def handle_data(self, data: str) -> None:
    if self._skipped and self._tag == "title":
      self.meta["title"] = data
    elif not self._skipped:
      self.text.append(data)


def _packed(text: str) -> str:
  """Hard and narrow spaces stay: they are what the templates replace."""
  return re.sub(r"[ \n\t]+", "", text)


def _printed(template: str, context: dict[str, Any]) -> tuple[dict[str, str], str]:
  html = render_html(template, context, [TEMPLATES_DIR])
  # What the stylesheet writes, and the running footer after the content as in react-pdf.
  html = html.replace("<li>", "<li>-")
  footer = re.search(r'<div class="footer">(.*?)</div>', html, re.S)
  assert footer
  html = html.replace(footer[0], "")
  body = _Document(html)
  return body.meta, _packed("".join(body.text) + "".join(_Document(footer[1]).text) + "Sida 1 av 1")


def _matches(template: str, context: dict[str, Any], expected: dict[str, Any]) -> None:
  meta, text = _printed(template, context)
  assert meta == {"title": expected["title"], "author": expected["author"] or "", "description": expected["subject"]}
  assert text == _packed("".join(expected["text"]))


def test_the_systemdokumentation(parity_fixture: Any) -> None:
  for case in parity_fixture("reports/systemdokumentation_text.expected.json.gz").cases:
    expected = our_texts({**case.result, "author": case.args[0]["company"]["name"]})
    _matches("reports/systemdokumentation.html", systemdokumentation_pdf_context(systemdokumentation_report(*case.args)), expected)


def test_the_semesterskuld(parity_fixture: Any) -> None:
  for case in parity_fixture("reports/semesterskuld_text.expected.json.gz").cases:
    report, check, company = to_js_value(case.args)  # In doubles, as the salary module computes.
    _matches("reports/semesterskuld.html", semesterskuld_pdf_context(report=report, check=check, company=company), case.result)
