"""Parity of corporate.api.02 (part 2) with Accounted: the aktiebok as CSV, how a kontrolluppgift names its recipient, the minutes (their
sentences, their content and what their PDF prints), what an election does to the roles and the disposition sentence.
docs/port/tools/parity/record_corporate_api02_minutes.py records the fixtures."""

from collections.abc import Sequence
from datetime import datetime
from html.parser import HTMLParser
from typing import Any

import pytest
from api.corporate import disposition_sentence
from api.corporate.capital import ku31
from api.corporate.csv_export import aktiebok_csv
from api.corporate.meetings import payloads
from api.corporate.meetings.effects import changes_roles, register_effects_from
from api.corporate.meetings.minutes_pdf import render_minutes_html
from api.corporate.meetings.minutes_pdf_data import build_minutes_pdf_data, minutes_filename
from api.corporate.meetings.minutes_text import decision_text
from api.corporate.meetings.payloads import PayloadCheck
from api.tests.parity.conftest import ParityCase, load_parity, parity_diff


def _cases(name: str) -> list[ParityCase]:
  cases = load_parity(f"corporate/minutes_{name}.expected.json.gz").cases
  assert cases
  return cases


def _parses_as_recorded(monkeypatch: pytest.MonkeyPatch, decisions: Sequence[Any], parsed: Sequence[Any]) -> None:
  """parse_decision_payload lands with corporate.api.02's part 3: until then the terms are the ones Accounted parsed."""

  def parse_decision_payload(kind: str, payload: Any) -> PayloadCheck:
    found = next(p for d, p in zip(decisions, parsed, strict=True) if (d["kind"], d["payload"]) == (kind, payload))
    return PayloadCheck(ok=found["ok"], payload=found["payload"])

  monkeypatch.setattr(payloads, "parse_decision_payload", parse_decision_payload)


def test_the_aktiebok_as_csv() -> None:
  for case in _cases("csv"):
    assert aktiebok_csv(*case.args) == case.result


def test_the_recipient_of_a_kontrolluppgift() -> None:
  for case in _cases("recipient"):
    name, personnummer, party = case.args
    identity = ku31.ku_recipient_identity("p", name, {"p": personnummer} if personnummer else {}, {"p": party} if party else {})
    assert not parity_diff({"split": list(ku31.split_name(name)), "identity": identity}, case.result, str(case.args))


def test_the_time_a_file_was_made() -> None:
  for case in _cases("timestamp"):
    assert ku31.stockholm_timestamp(datetime.fromisoformat(case.args[0])) == case.result


def test_the_sentence_of_every_kind_of_decision(monkeypatch: pytest.MonkeyPatch) -> None:
  texts = set()
  for case in _cases("text"):
    decision, ctx = case.args
    _parses_as_recorded(monkeypatch, [decision], [case.result["parsed"]])
    assert decision_text(decision, ctx) == case.result["text"], case.args
    texts.add(case.result["text"])
  assert len(texts) > 200


def test_what_the_elections_do_to_the_roles(monkeypatch: pytest.MonkeyPatch) -> None:
  for case in _cases("effects"):
    roles, decisions, meeting_date = case.args
    _parses_as_recorded(monkeypatch, decisions, case.result["parsed"])
    view = register_effects_from(roles, decisions, meeting_date)
    assert not parity_diff(view, case.result["view"], str(case.args))
    assert changes_roles(view) is case.result["changes"]


def test_the_disposition_sentence() -> None:
  for case in _cases("sentence"):
    stored, dividend = case.args
    assert (stored is not None and disposition_sentence.is_generated_disposition_text(stored)) is case.result["generated"], stored
    assert disposition_sentence.proposal_text_without_amounts(stored, dividend) == case.result["without"]
    assert disposition_sentence.stated_dividend(dividend) == case.result["stated"]


class _Texts(HTMLParser):
  """The texts of the document's innermost blocks, page section by page section."""

  def __init__(self) -> None:
    super().__init__()
    self.pages: list[list[str]] = []
    self._own = ""

  def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
    self._own = ""
    if tag == "section":
      self.pages.append([])

  def handle_data(self, data: str) -> None:
    self._own += data

  def handle_endtag(self, tag: str) -> None:
    if tag in ("div", "td", "th") and self._own.strip():
      self.pages[-1].append(self._own)
    self._own = ""


def _printed(html: str) -> list[list[str]]:
  parser = _Texts()
  parser.feed(html[html.index("<body>") :])
  return parser.pages


def test_the_content_and_the_pages_of_the_minutes() -> None:
  for case in _cases("minutes"):
    view, company, generated_at = case.args
    data = build_minutes_pdf_data(view, company, generated_at)
    assert not parity_diff(data, case.result["data"], str(view))
    assert minutes_filename(view) == case.result["filename"]
    # The footer is the first text after the header here, the last of the page in react-pdf's tree.
    pages = [[page[0], page[1], *page[3:], page[2]] for page in _printed(render_minutes_html(data))]
    assert pages == case.result["pages"]
