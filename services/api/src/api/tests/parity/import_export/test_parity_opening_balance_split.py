"""The opening balance split per project against Accounted's
(docs/port/tools/parity/record_import_export_opening_balance_split.py)."""

from dataclasses import asdict
from decimal import Decimal
from typing import Any

from api.sie.opening_balance.split_per_project import changed_amount, plan_opening_balance_split, plan_rattelse_calls, split_fingerprint


def _split(lines: list[dict[str, Any]], objects: list[Any], accumulating: list[str] | None, documented: list[str], maximum: int) -> dict[str, Any]:
  accounts = plan_opening_balance_split(
    current_lines=[{**line, **{side: Decimal(str(line[side])) for side in ("debit_amount", "credit_amount")}} for line in lines],  # type: ignore[typeddict-item]
    object_balances={number: [{**part, "amount": float(part["amount"])} for part in parts] for number, parts in objects},
    account_names={"1470": "Pågående arbeten"},
    line_ids_with_documents=documented,
    accumulating_dimensions=accumulating,
  )
  return {
    "accounts": accounts,
    "calls": [[asdict(step) for step in call] for call in plan_rattelse_calls(accounts, maximum)],
    "changed": changed_amount(accounts),
    "fingerprint": split_fingerprint("ib-1", accounts),
  }


def test_split_opening_balance(parity_fixture: Any, assert_parity: Any) -> None:
  fixture = parity_fixture("import_export/split_opening_balance.expected.json.gz")
  # Every way an account can come out is in the fixture.
  outcomes = {(account["status"], account["skip_reason"]) for case in fixture.cases for account in case.result["accounts"]}
  assert outcomes == {("change", None), ("unchanged", None), *(("skipped", reason) for reason in ("existing_split", "foreign_currency", "line_document"))}
  assert_parity(_split, fixture)
