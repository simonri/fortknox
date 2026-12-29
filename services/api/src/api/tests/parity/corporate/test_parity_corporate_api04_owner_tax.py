"""Parity of corporate.api.04 (part 1) with Accounted: the KU20 file, the låneförbud, the owner loans against the ledger, and what the K10
underlag and the special list print. docs/port/tools/parity/record_corporate_api04_owner_tax.py records the fixtures."""

from typing import Any

from api.corporate.owner_tax import ku20_xml, loan_ban, pdf
from api.corporate.owner_tax.k10_math import compute_k10
from api.corporate.owner_tax.k10_parameters import k10_parameters
from api.corporate.owner_tax.reconcile import reconcile_loan_accounts
from api.tests.parity.conftest import ParityCase, load_parity, parity_diff
from api.tests.parity.corporate.printed import printed_pages


def _cases(name: str) -> list[ParityCase]:
  cases = load_parity(f"corporate/owner_loans_{name}.expected.json.gz").cases
  assert cases
  return cases


def test_the_ku20_file() -> None:
  codes, written = set(), 0
  for case in _cases("file"):
    (file,) = case.args
    issues = ku20_xml.validate_ku20_file(file)
    assert not parity_diff(issues, case.result["issues"], str(file)[:300])
    codes |= {issue["code"] for issue in issues}
    if not issues:
      written += 1
      assert ku20_xml.build_ku20_xml(file) == case.result["xml"]
  assert written > 50
  assert {"KU20_INTEREST", "KU20_TAX", "KU20_NO_RECIPIENTS", "KU20_SPECIFICATION_DUPLICATE", "KU20_ADDRESS_REQUIRED"} <= codes


def test_the_laneforbud() -> None:
  statuses = set()
  for case in _cases("loan_ban"):
    result = loan_ban.assess_loan_ban(case.args[0])
    assert not parity_diff(result, case.result, str(case.args))
    statuses.add((result["status"], result["exception"]))
  assert len(statuses) == 7


def test_the_register_against_the_ledger() -> None:
  matches = set()
  for case in _cases("reconcile"):
    result = reconcile_loan_accounts(*case.args)
    assert not parity_diff(result, case.result, str(case.args), signed_zero=False)
    matches |= {row["matches"] for row in result}
  assert matches == {True, False, None}


def _rebranded(pages: Any) -> Any:
  return [[text.replace("beräknat av Accounted ur", "beräknat av Fortknox ur") for text in page] for page in pages]


def test_what_the_k10_underlag_prints() -> None:
  for case in _cases("k10_pdf"):
    data, figures = case.args
    result = compute_k10({**figures, "params": k10_parameters(2026)})
    assert not parity_diff(result["lines"], case.result["lines"], str(figures))
    html = pdf.render_k10_underlag_html({**data, "owner": {**data["owner"], "result": result}})
    assert printed_pages(html) == _rebranded(case.result["pages"])


def test_what_the_special_list_prints() -> None:
  for case in _cases("special_list_pdf"):
    assert printed_pages(pdf.render_special_list_html(case.args[0])) == case.result


def test_the_vocabulary() -> None:
  (case,) = _cases("vocabulary")
  assert case.result == {
    "circle": loan_ban.LOAN_CIRCLE_LABELS_SV,
    "small_holding": loan_ban.SMALL_HOLDING_PCT,
    "blankett": ku20_xml.KU20_BLANKETT_NUMBER,
    "income_year": ku20_xml.KU20_INCOME_YEAR,
  }
