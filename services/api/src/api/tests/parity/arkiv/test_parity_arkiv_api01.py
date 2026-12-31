"""Parity of arkiv.api.01 (part 2) with Accounted: what a record derives, and the pages and quotes of a question.
docs/port/tools/parity/record_arkiv_api01.py records the fixtures."""

from collections import Counter

from api.arkiv.agreements.derive import derive_agreement
from api.arkiv.ask import quote_on_page, select_ask_pages
from api.tests.parity.conftest import ParityCase, load_parity, parity_diff


def _cases(name: str) -> list[ParityCase]:
  cases = load_parity(f"arkiv/{name}.expected.json.gz").cases
  assert cases
  return cases


def test_what_a_record_derives() -> None:
  seen: Counter[str] = Counter()
  for case in _cases("derive_agreement"):
    schema_type, payload, review_fields, today = case.args
    derived = derive_agreement(schema_type=schema_type, payload=payload, review_fields=review_fields, today=today)
    assert not parity_diff(derived, case.result, str(case.args))
    if derived:
      seen.update([f"obligation.{o.kind}" for o in derived.obligations] + [f"deadline.{d.key}" for d in derived.deadlines])
  assert len(seen) == 11
  assert min(seen.values()) >= 5


def test_the_pages_sent_with_a_question() -> None:
  for case in _cases("ask_pages"):
    pages, question, wanted = case.args
    texts = [{"pageNo": number, "text": text * repeats, "words": None} for number, (text, repeats) in enumerate(pages, 1)]
    assert [p["pageNo"] for p in select_ask_pages(texts, question, wanted)] == case.result, case.args


def test_a_quote_on_its_page() -> None:
  results = [quote_on_page(*case.args) == case.result for case in _cases("ask_quote")]
  assert all(results), results
