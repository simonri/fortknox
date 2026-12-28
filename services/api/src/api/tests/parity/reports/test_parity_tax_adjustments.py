"""The skattemässiga justeringar the books give, against Node (docs/port/tools/parity/record_reports_tax_adjustments.py)."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from api.reports.tax_adjustments import build_tax_adjustment_items, detected_tax_adjustment_accounts, summarize_tax_adjustments


def accounts(form: Any) -> list[dict[str, Any]]:
  return [
    {
      "accountNumber": account.account_number,
      "sourceKey": account.source_key,
      "adjustmentType": account.adjustment_type,
      "description": account.description,
      **({"ink2sField": account.ink2s_field} if account.ink2s_field else {}),
      **({} if account.included_by_default else {"includedByDefault": False}),
    }
    for account in detected_tax_adjustment_accounts(form)
  ]


def money(rows: Sequence[Mapping[str, Any]], *columns: str) -> list[dict[str, Any]]:
  return [{**row, **{column: Decimal(str(row[column])) for column in columns}} for row in rows]


def adjustments(form: Any, balances: list[dict[str, Any]], persisted: list[dict[str, Any]], register: Any) -> dict[str, Any]:
  items, overridden = build_tax_adjustment_items(
    form, money(balances, "closing_debit", "closing_credit"), money(persisted, "amount"), None if register is None else Decimal(str(register))
  )
  return {**summarize_tax_adjustments(items), "deficitOverridden": overridden}


def test_the_accounts_detected_for_each_legal_form(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(accounts, parity_fixture("reports/tax_adjustment_accounts.expected.json.gz"))


def test_the_years_items_and_sums(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(adjustments, parity_fixture("reports/tax_adjustments.expected.json.gz"))
