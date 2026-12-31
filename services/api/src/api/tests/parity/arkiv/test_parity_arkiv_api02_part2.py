"""Parity of arkiv.api.02 part 2 with Accounted: the lint's checks and its autonomy ladder, the type filter of list_records and
the map's instructions. docs/port/tools/parity/record_arkiv_api02_part2.py records the fixtures."""

from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict
from decimal import Decimal
from enum import StrEnum
from typing import Any

import pytest
from api.arkiv.facts.derive_company import LedgerLine
from api.arkiv.lint.autonomy import audit_one_in, autonomy_level, tally_audits
from api.arkiv.lint.checks import (
  EXPECTATION_RULES,
  AgreementForLint,
  FindingDraft,
  accounting_method_from_text,
  agreement_findings,
  duplicate_documents,
  expected_documents,
  fiscal_year_start_month,
  moms_period_from_text,
  settings_mismatches,
  stuck_documents,
)
from api.arkiv.list_records import types_for
from api.arkiv.map import BRAIN_HOW_TO, RAW_HOW_TO
from api.tests.parity.conftest import ParityCase, load_parity, parity_diff


def _cases(name: str) -> list[ParityCase]:
  cases = load_parity(f"arkiv/{name}.expected.json.gz").cases
  assert cases
  return cases


def _drafts(findings: Iterable[FindingDraft]) -> list[dict[str, Any]]:
  return [{name: str(value) if isinstance(value, StrEnum) else value for name, value in asdict(f).items()} for f in findings]


def _agreements(rows: list[dict[str, Any]]) -> list[AgreementForLint]:
  return [AgreementForLint(**row) for row in rows]


def test_the_expectation_rules() -> None:
  recorded = _cases("expectation_rules")[0].result
  assert [(r.id, r.expected_type, r.agreement_kind, r.label, r.hint, r.min_months) for r in EXPECTATION_RULES] == [
    (r["id"], r["expectedType"], r["agreementKind"], r["label"], r["hint"], r["minMonths"]) for r in recorded
  ]
  assert [([tuple(c) for c in r.cost], [tuple(b) for b in r.balance]) for r in EXPECTATION_RULES] == [
    ([(r["cost"]["from"], r["cost"]["to"])], [(b["from"], b["to"]) for b in r.get("balance", [])]) for r in recorded
  ]


def test_the_wording_of_a_setting() -> None:
  for case in _cases("settings_wording"):
    text = case.args[0]
    assert [moms_period_from_text(text), accounting_method_from_text(text), fiscal_year_start_month(text)] == case.result, text


def test_the_settings_a_fact_contradicts() -> None:
  seen: Counter[str] = Counter()
  for case in _cases("settings_mismatches"):
    found = _drafts(settings_mismatches(*case.args))
    assert not parity_diff(found, case.result, str(case.args))
    seen.update(f["key"] for f in found)
  assert len(seen) == 8


def test_the_findings_of_the_agreements() -> None:
  seen: Counter[str] = Counter()
  for case in _cases("agreement_findings"):
    rows, today = case.args
    found = _drafts(agreement_findings(_agreements(rows), today))
    assert not parity_diff(found, case.result, today)
    seen.update(f["kind"] for f in found)
  assert len(seen) == 3
  assert min(seen.values()) >= 10


def test_duplicate_and_stuck_documents() -> None:
  found = 0
  for case in _cases("document_findings"):
    contents, jobs = case.args
    actual = [_drafts(duplicate_documents(contents)), _drafts(stuck_documents(jobs))]
    assert not parity_diff(actual, case.result, str(case.args))
    found += len(actual[0])
  assert found >= 20


def test_what_the_books_say_should_exist() -> None:
  seen: Counter[str] = Counter()
  for case in _cases("expected_documents"):
    lines, rows, today = case.args
    ledger = [LedgerLine(account, day, Decimal(debit), Decimal(credit)) for account, day, debit, credit in lines]
    found = _drafts(expected_documents(ledger, _agreements(rows), today))
    assert not parity_diff(found, case.result, today)
    seen.update(f["key"] for f in found)
  assert len(seen) == 2
  assert min(seen.values()) >= 5


def test_the_autonomy_ladder() -> None:
  levels: Counter[int] = Counter()
  for case in _cases("autonomy"):
    tallies = tally_audits(case.args[0])
    actual = [[schema_type, t.audited, t.changed, autonomy_level(t), audit_one_in(autonomy_level(t))] for schema_type, t in tallies.items()]
    assert actual == case.result
    levels.update(row[3] for row in actual)
  assert set(levels) >= {0, 1, 2}


def test_the_types_of_a_filter() -> None:
  for case in _cases("record_types"):
    if hasattr(case.result, "message"):
      with pytest.raises(ValueError) as refused:
        types_for(case.args[0])
      assert str(refused.value) == case.result.message
    else:
      assert types_for(case.args[0]) == case.result, case.args


def test_the_instructions_of_the_map() -> None:
  with_brain, raw = _cases("empty_map")
  assert (list(BRAIN_HOW_TO), list(RAW_HOW_TO)) == (with_brain.result["how_to"], raw.result["how_to"])
