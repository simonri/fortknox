"""The momsdeklaration's local checks and its filing gate against Node (docs/port/tools/parity/record_reports_vat_checks.py):
every finding, its Swedish text and its order, on 900 declarations and on 500 periods of reverse charge."""

import json
from typing import Any

from api.reports.vat_declaration import vat_clearing_accounts
from api.reports.vat_declaration_checks import run_vat_declaration_checks, self_assessed_vat_without_any_input_vat
from api.reports.vat_filing_gate import is_filing_blocked, rc_basis_totals_by_rate, with_rc_basis_gap_findings


def vat_checks(rutor: dict[str, Any], totals: dict[str, Any] | None, context: Any) -> dict[str, Any]:
  return {"findings": run_vat_declaration_checks(rutor, totals, context), "selfAssessed": self_assessed_vat_without_any_input_vat(rutor)}


def vat_gate(rutor: dict[str, Any], totals: dict[str, Any], own: dict[str, Any], scan: Any, with_evidence: bool) -> dict[str, Any]:
  rates = {account: float(rate) for account, rate in own["rates"].items()}
  by_rate = rc_basis_totals_by_rate(totals, {"explicitAccounts": own["explicit"], "rcBasisRateByAccount": rates})
  checks = run_vat_declaration_checks(rutor)
  findings = with_rc_basis_gap_findings(checks, scan, {"rutor": rutor, "rcBasisByRate": by_rate} if with_evidence else None)
  clearing = vat_clearing_accounts({"mappingByAccount": dict.fromkeys(own["boxes"])})
  return {"rcBasisByRate": by_rate, "findings": findings, "blocked": is_filing_blocked(findings), "clearing": clearing}


def rebranded(fixture: Any) -> Any:
  """The product's name is the one intended difference."""
  for case in fixture.cases:
    case.result["findings"] = json.loads(json.dumps(case.result["findings"]).replace("Accounted", "Fortknox"))
  return fixture


def test_the_findings_of_a_declaration(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(vat_checks, rebranded(parity_fixture("reports/vat_checks.expected.json.gz")))


def test_what_the_filing_gate_says_of_a_period(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(vat_gate, rebranded(parity_fixture("reports/vat_gate.expected.json.gz")), signed_zero=False)
