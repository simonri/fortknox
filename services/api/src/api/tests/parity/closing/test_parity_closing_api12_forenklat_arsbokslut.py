"""Golden parity of the förenklat årsbokslut's layout, account mapping and statements, and of the figures last year's NE-bilaga
hands on (recorded by docs/port/tools/parity/record_closing_api12_forenklat_arsbokslut.py)."""

from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from api.annual_report.trial_balance import TrialBalancePair, TrialBalanceRow
from api.closing.forenklat_arsbokslut.account_mapping import is_result_account, is_statement_account, k1_exclusion_for_account, k1_post_for_account
from api.closing.forenklat_arsbokslut.bilaga2 import ASSET_POSTS, BALANSRAKNING_LAYOUT, RESULTATRAKNING_LAYOUT, K1LayoutRow, Summa
from api.closing.forenklat_arsbokslut.engine import K1EngineInput, compute_forenklat_arsbokslut
from api.closing.forenklat_arsbokslut.types import K1Computation
from api.closing.ne_declaration_inputs import carried_inputs


def test_the_layout(parity_fixture, assert_parity) -> None:
  def layout(rows: Sequence[K1LayoutRow]) -> list[dict[str, Any]]:
    return [
      {"kind": row.kind, "key": row.key, "label": row.label}
      | ({"terms": list(row.terms)} if isinstance(row, Summa) else {})
      | ({"always": True} if isinstance(row, Summa) and row.always else {})
      for row in rows
    ]

  fixture = parity_fixture("closing/forenklat_arsbokslut_layout.expected.json.gz")
  assert_parity(
    lambda: {"resultatrakning": layout(RESULTATRAKNING_LAYOUT), "balansrakning": layout(BALANSRAKNING_LAYOUT), "assets": sorted(ASSET_POSTS)}, fixture
  )


def test_the_post_of_every_account(parity_fixture, assert_parity) -> None:
  def mapping(numbers: list[str]) -> list[list[Any]]:
    return [
      [
        k1_post_for_account(number, -1),
        k1_post_for_account(number, 1),
        k1_exclusion_for_account(number),
        is_statement_account(number),
        is_result_account(number),
      ]
      for number in numbers
    ]

  assert_parity(mapping, parity_fixture("closing/forenklat_arsbokslut_mapping.expected.json.gz"))


def test_the_statements_and_checks(parity_fixture, assert_parity) -> None:
  codes: Counter[str] = Counter()

  def rows(balances: list[list[Any]]) -> list[TrialBalanceRow]:
    return [
      {"account_number": number, "account_name": f"Konto {number}", "closing_debit": debit, "closing_credit": credit} for number, debit, credit in balances
    ]

  def year(books: Mapping[str, Any] | None) -> TrialBalancePair | None:
    return TrialBalancePair(rows(books["full"]), rows(books["preClosing"])) if books else None

  def statements(given: Mapping[str, Any]) -> K1Computation:
    current = year(given["current"])
    assert current
    computed = compute_forenklat_arsbokslut(
      K1EngineInput(current, year(given["previous"]), given["isClosed"], given["closingAccount"], given.get("previousUnavailable", False))
    )
    codes.update(check["code"] for check in (*computed["blockers"], *computed["warnings"]))
    return computed

  assert_parity(statements, parity_fixture("closing/forenklat_arsbokslut_statements.expected.json.gz"))
  # Every check the engine makes, many times over.
  assert len(codes) == 10
  assert min(codes.values()) > 20


def test_what_last_years_ne_bilaga_hands_on(parity_fixture, assert_parity) -> None:
  assert_parity(carried_inputs, parity_fixture("closing/ne_declaration_carried.expected.json.gz"))
