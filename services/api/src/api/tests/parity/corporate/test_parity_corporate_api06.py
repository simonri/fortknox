"""Parity of corporate.api.06 (part 1) with Accounted: the formation documents built from the founder's answers, bolaget.md, and the
numbers they print. docs/port/tools/parity/record_corporate_api06.py records the fixtures."""

import json
from collections import Counter
from decimal import Decimal

from api.corporate.formation.answers import parse_answers
from api.corporate.formation.documents import facts
from api.corporate.formation.documents.bolaget_md import build_bolaget_markdown
from api.corporate.formation.documents.format import count, kr, kronor, percent_text
from api.corporate.formation.documents.service import build_formation_document
from api.tests.parity.conftest import ParityCase, load_parity, parity_diff


def _cases(name: str) -> list[ParityCase]:
  cases = load_parity(f"corporate/{name}.expected.json.gz").cases
  assert cases
  return cases


def test_the_formation_documents() -> None:
  built: Counter[str] = Counter()
  for case in _cases("formation_documents"):
    raw, ctx, slugs = case.args
    a = parse_answers(raw)
    documents = {slug: build_formation_document(slug, a, ctx) for slug in slugs}
    result = {
      "documents": documents,
      "markdown": build_bolaget_markdown(a, ctx),
      "firstYear": facts.first_fiscal_year(a, ctx["today"]),
      "firstYearSentence": facts.first_fiscal_year_sentence(a),
      "ranges": [facts.range_text(r) for r in facts.share_ranges(a)],
    }
    assert not parity_diff(json.loads(json.dumps(result), parse_float=Decimal), case.result, str(raw)[:300])
    built.update(slug for slug, document in documents.items() if document)
  assert set(built) == {"verksamt", "bolagsordning", "aktiebok", "bank", "aktieagaravtal"}
  assert min(built.values()) > 50


def test_the_numbers_they_print() -> None:
  for case in _cases("formation_numbers"):
    (value,) = case.args
    result = {"kr": kr(value), "kronor": kronor(value), "count": count(value), "percent": percent_text(value)}
    assert not parity_diff(result, case.result, str(value))
