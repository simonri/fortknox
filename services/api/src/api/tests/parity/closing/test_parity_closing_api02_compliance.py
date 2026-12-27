"""Golden parity of what an årsredovisning still lacks: its capabilities, eligibility, completeness, the omission of the
kassaflödesanalys and the check against the iXBRL statements (recorded by
docs/port/tools/parity/record_closing_api02_compliance.py)."""

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from api.annual_report.capabilities import get_annual_report_capabilities
from api.annual_report.completeness import validate_annual_report_completeness, validate_statement_integrity
from api.annual_report.eligibility import K3ScopeInput, evaluate_annual_report_eligibility
from api.annual_report.ixbrl.k2_mapper import K2MappingResult, k2_legal_form_of, map_trial_balances_to_k2
from api.annual_report.k3_presentation import to_k3_presentation
from api.annual_report.model import apply_cash_flow_omission
from api.annual_report.statement_rows import build_br_rows, build_rr_rows
from api.annual_report.trial_balance import TrialBalancePair
from api.settings import settings
from api.tests.parity.closing.test_parity_closing_api02 import _branded, _snake
from api.tests.parity.conftest import load_parity, parity_diff

type Row = dict[str, Any]

FLAGS = ("K3_ARSREDOVISNING_ENABLED", "K3_IXBRL_ENABLED", "BOLAGSVERKET_FILING_ENABLED")


def _set_flags(monkeypatch: pytest.MonkeyPatch, flags: list[str]) -> None:
  for name, value in zip(FLAGS, flags, strict=True):
    monkeypatch.setattr(settings, name, value)


def _check(name: str, port: Callable[..., Any]) -> None:
  failures: list[str] = []
  cases = load_parity(f"closing/{name}.expected.json.gz").cases
  assert cases
  for index, case in enumerate(cases):
    # The report's own keys are stored as the TS spells them; none of these answers has a camelCase key.
    failures += parity_diff(port(*case.args), _branded(case.result), f"case {index}", signed_zero=False)
  report = "\n".join(failures[:20])
  assert not failures, f"{len(failures)} differences\n{report}"


def test_the_capabilities(monkeypatch: pytest.MonkeyPatch) -> None:
  def port(flags: list[str], entity_type: str, framework: Any, eligible: bool | None) -> Any:
    _set_flags(monkeypatch, flags)
    eligibility: Any = None if eligible is None else {"digital_filing_eligible": eligible}
    return get_annual_report_capabilities(entity_type, framework, eligibility)

  _check("capabilities", port)


def test_the_eligibility(monkeypatch: pytest.MonkeyPatch) -> None:
  def port(flags: list[str], given: Row) -> Any:
    _set_flags(monkeypatch, flags)
    given = _snake(given)
    k3 = given.pop("k3", None)
    return evaluate_annual_report_eligibility(**given, k3=K3ScopeInput(**k3) if k3 else None)

  _check("eligibility", port)


def test_the_completeness(monkeypatch: pytest.MonkeyPatch) -> None:
  def port(flags: list[str], given: Row) -> Any:
    _set_flags(monkeypatch, flags)
    return validate_annual_report_completeness(**_snake(given))

  _check("completeness", port)


def test_the_omission_of_the_kassaflodesanalys() -> None:
  def port(report: Any, eligibility: Any, metrics: Any, profile: Any) -> Any:
    apply_cash_flow_omission(report, eligibility, metrics, profile)
    return report

  _check("cash_flow_omission", port)


def _mapping(entity_type: str, framework: str, years: Row) -> K2MappingResult:
  current, previous = (TrialBalancePair(year["full"], year["preClosing"]) if year else None for year in (years["current"], years["previous"]))
  assert current
  mapping = map_trial_balances_to_k2(current, previous, legal_form=k2_legal_form_of(entity_type))
  return to_k3_presentation(mapping, current.full, previous.full if previous else None) if framework == "k3" else mapping


def test_the_check_against_the_ixbrl_statements() -> None:
  def port(entity_type: str, framework: str, printed: Row, tagged: Row) -> Any:
    mapping, ixbrl = (_mapping(entity_type, framework, years) for years in (printed, tagged))
    balance = build_br_rows(mapping)
    report: Any = {
      "accounting_framework": framework,
      "company": {"entity_type": entity_type},
      "resultatrakning": build_rr_rows(mapping),
      "balansrakning": {
        "assets": balance.assets,
        "equity_liabilities": balance.equity_liabilities,
        "total_assets": mapping.totals.tillgangar.current,
        "total_equity_liabilities": mapping.totals.eget_kapital_skulder.current,
      },
      "forvaltningsberattelse": {"resultatdisposition_amounts": {"current_year_result": mapping.totals.arets_resultat.current}},
    }
    return validate_statement_integrity(report, SimpleNamespace(rr=ixbrl.rr, br=ixbrl.br, totals=ixbrl.totals))

  _check("ixbrl_statements", port)
