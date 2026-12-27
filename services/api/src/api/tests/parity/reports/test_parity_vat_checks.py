"""The momsdeklaration's local checks against Node (docs/port/tools/parity/record_reports_vat_checks.py): every finding, its
Swedish text and its order, on 900 declarations."""

import json
from typing import Any

from api.reports.vat_declaration_checks import run_vat_declaration_checks, self_assessed_vat_without_any_input_vat


def vat_checks(rutor: dict[str, Any], totals: dict[str, Any] | None, context: Any) -> dict[str, Any]:
  return {"findings": run_vat_declaration_checks(rutor, totals, context), "selfAssessed": self_assessed_vat_without_any_input_vat(rutor)}


def test_the_findings_of_a_declaration(parity_fixture: Any, assert_parity: Any) -> None:
  fixture = parity_fixture("reports/vat_checks.expected.json.gz")
  # The product's name is the one intended difference.
  fixture.cases[:] = [type(c)(args=c.args, result=json.loads(json.dumps(c.result).replace("Accounted", "Fortknox"))) for c in fixture.cases]
  assert_parity(vat_checks, fixture)
