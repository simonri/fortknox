"""Golden parity of the canonical årsredovisning's own steps, the identifier of a moderföretag, and what is put on a locked
version's iXBRL input (recorded by docs/port/tools/parity/record_closing_api03_model.py)."""

from collections.abc import Callable
from typing import Any

from api.annual_report.build_data import K3BuildContext
from api.annual_report.disclosures.evaluation import normalize_disclosure_answers
from api.annual_report.disclosures.facts import DeferredTaxInBooks, DisclosureFacts
from api.annual_report.ixbrl.input_warnings import without_agm_warnings, without_signature_warnings
from api.annual_report.model import apply_k3_disclosures, k3_first_year_status, report_metrics
from api.annual_report.parent_company_identifier import is_valid_parent_company_identifier
from api.annual_report.version_ixbrl import overlay_version_signatures
from api.companies.accounting_framework import PreviousYearFramework
from api.tests.parity.closing.test_parity_closing_api02 import _branded, _snake
from api.tests.parity.conftest import load_parity, parity_diff

type Row = dict[str, Any]


def _check(name: str, port: Callable[..., Any], expected: Callable[[Any], Any] = _branded) -> None:
  failures: list[str] = []
  cases = load_parity(f"closing/{name}.expected.json.gz").cases
  assert cases
  for index, case in enumerate(cases):
    failures += parity_diff(port(*case.args), expected(case.result), f"case {index} {case.args if name == 'parent_company_identifier' else ''}")
  report = "\n".join(failures[:20])
  assert not failures, f"{len(failures)} differences\n{report}"


def test_the_first_k3_year() -> None:
  def port(given: Row) -> str:
    return k3_first_year_status(
      PreviousYearFramework(**given["previousYear"]), has_previous_period=given["hasPreviousPeriod"], profile_answer=given["profileAnswer"]
    )

  _check("k3_first_year", port)


def test_the_size_metrics() -> None:
  _check("report_metrics", lambda report, employees, previous_override: report_metrics(report, employees, previous_override))


def test_the_disclosure_matrix_applied_to_a_report() -> None:
  def port(report: Any, k3: Row, eligibility: Any, profile: Any, first_year: Any) -> Any:
    facts = _snake(k3["facts"])
    facts["deferred_tax_in_books"] = DeferredTaxInBooks(**facts["deferred_tax_in_books"])
    context = K3BuildContext(DisclosureFacts(**facts), normalize_disclosure_answers(k3["answers"]), PreviousYearFramework(None, None, None, False))
    apply_k3_disclosures(report, context, eligibility, profile, first_year)
    return report

  _check("k3_disclosures", port)


def test_the_identifier_of_a_moderforetag() -> None:
  _check("parent_company_identifier", is_valid_parent_company_identifier)


def test_the_signatures_put_on_a_locked_version() -> None:
  def port(given: Row, rows: list[Row], complete: bool) -> Row:
    ixbrl = _snake(given)
    overlay_version_signatures(ixbrl, rows, complete=complete)
    return ixbrl

  _check("version_signatures", port, _snake)


def test_the_warnings_dropped_once_the_facts_are_in() -> None:
  _check(
    "input_warnings",
    lambda warnings, date, decision: [without_signature_warnings(warnings), without_agm_warnings(warnings, date=date, decision=decision)],
  )
