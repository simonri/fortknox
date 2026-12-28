"""The INK3 underlag against Node (docs/port/tools/parity/record_reports_ink3.py): which box each account goes to, the arithmetic
read off the field table, and the whole underlag over 200 generated years."""

from collections.abc import Callable, Mapping
from typing import Any

from api.reports.ink3.account_mapping import FieldTarget, NetTarget, ink3_account_target
from api.reports.ink3.engine import Ink3EngineInput, compute_ink3_underlag
from api.reports.ink3.field_table import INK3_FIELD_TABLES, ink3_beskattningsperiod
from api.reports.ink3.layout import INK3_DERIVED_CODES, INK3_EXCLUSIVE_PAIRS, ink3_layout
from api.reports.ink3.types import Ink3Result
from api.tests.parity.conftest import ParityFixture

type Load = Callable[[str], ParityFixture]

TABLE = INK3_FIELD_TABLES["2026P4"]


def target_of(account: str) -> dict[str, str] | None:
  match ink3_account_target(account):
    case None:
      return None
    case FieldTarget(code):
      return {"kind": "field", "code": code}
    case NetTarget(plus, minus):
      return {"kind": "net", "plusCode": plus, "minusCode": minus}
    case _:
      return {"kind": "result"}


def underlag(given: Mapping[str, Any]) -> Ink3Result:
  return compute_ink3_underlag(
    Ink3EngineInput(
      table=TABLE,
      inputs=given["inputs"],
      closed_rows=given["closedRows"],
      pre_closing_rows=given["preClosingRows"],
      closing_account=given["closingAccount"],
      fonder=given["fonder"],
      closing_year=given["closingYear"],
      is_closed=given["isClosed"],
      has_linked_closing_entry=given["hasLinkedClosingEntry"],
    )
  )


def test_the_accounts_and_the_arithmetic(parity_fixture: Load) -> None:
  theirs = parity_fixture("reports/ink3_tables.expected.json.gz").cases[0].result
  layout = ink3_layout(TABLE)
  assert {account: target_of(account) for account in theirs["targets"]} == theirs["targets"]
  assert {
    "assets": list(layout.asset_codes),
    "equity_liabilities": list(layout.equity_liability_codes),
    "twins": dict(layout.taxable_twin),
    "income": [{"code": code, "sign": "+" if factor == 1 else "-"} for code, factor in layout.income_statement.items()],
    "surplus": [{"code": code, "factor": factor} for code, factor in layout.surplus_terms.items()],
    "derived": sorted(INK3_DERIVED_CODES),
    "pairs": [list(pair) for pair in INK3_EXCLUSIVE_PAIRS],
    "periods": {end: ink3_beskattningsperiod(end) for end in theirs["periods"]},
  } == {key: value for key, value in theirs.items() if key != "targets"}


def test_the_fields_of_an_empty_year(parity_fixture: Load, assert_parity: Callable[..., None]) -> None:
  inputs = {"allmannyttig": None, "accountTreatments": {}, "fieldOverrides": {}}
  empty = {"inputs": inputs, "closedRows": [], "preClosingRows": [], "closingAccount": "2069", "fonder": [], "closingYear": 2026}
  assert_parity(lambda: underlag({**empty, "isClosed": True, "hasLinkedClosingEntry": False}), parity_fixture("reports/ink3_empty.expected.json.gz"))


def test_the_underlag_of_generated_years(parity_fixture: Load, assert_parity: Callable[..., None]) -> None:
  keys = ("value", "computed", "source", "needsInput", "needsInputReason", "accounts")

  def reduced(given: Mapping[str, Any]) -> dict[str, Any]:
    result = underlag(given)
    filled = [f for f in result["fields"] if f["value"] or f["computed"] or f["needsInput"] or f["accounts"]]
    return {**result, "fields": {f["code"]: {key: f[key] for key in keys} for f in filled}}  # type: ignore[literal-required]

  assert_parity(reduced, parity_fixture("reports/ink3_underlag.expected.json.gz"), signed_zero=False, max_report=3)
