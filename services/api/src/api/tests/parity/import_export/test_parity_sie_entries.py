"""What an SIE import books from a file against Accounted's (docs/port/tools/parity/record_import_export_sie_entries.py).
Accounted's parser read the files, so what it read is in the fixture."""

from datetime import date
from decimal import Decimal
from typing import Any

from api.sie.import_entries import build_sie_migration_adjustment_entry, build_sie_opening_balance_entry, result_closing_movements_of, validate_ib_balance
from api.sie.import_preview import generate_import_preview
from api.sie.voucher_preparation import compute_voucher_number_ranges, prepare_sie_vouchers, series_numbered_in_order
from api.tests.parity.conftest import parity_diff

type Args = tuple[str, list[list[str]], list[str] | None, str]


def _run(recorded: dict[str, Any], args: Args) -> dict[str, Any]:
  _, mapped, accumulating, difference_account = args
  parsed = {**recorded, "vouchers": [{**voucher, "date": date.fromisoformat(voucher["date"])} for voucher in recorded["vouchers"]]}
  accounts: dict[str, str] = dict(mapped)
  mappings = [
    {"targetAccount": target, "confidence": 1 if source == target else 0.5, "matchType": "exact" if target else "manual"} for source, target in mapped
  ]

  ib = validate_ib_balance(parsed, accounts)
  opening = build_sie_opening_balance_entry("fp-1", parsed, accounts, ib.rounding_adjustment, "IB", difference_account, accumulating=accumulating)

  in_order = series_numbered_in_order(parsed["vouchers"])
  half = len(parsed["vouchers"]) // 2
  groups: list[dict[str, Any]] = []
  for start, vouchers in ((0, parsed["vouchers"][:half]), (half, parsed["vouchers"][half:])):
    carried = {"pending_number_gaps": groups[0]["pendingNumberGaps"], "last_source_numbers": groups[0]["lastSourceNumbers"]} if groups else {}
    groups.append(
      prepare_sie_vouchers(
        {**parsed, "vouchers": vouchers},
        accounts,
        "A",
        "import-1",
        start_ordinal=start,
        account_ids={"1930": "id-1930"},
        has_current_year_ib=opening is not None,
        numbered_in_order=in_order,
        **carried,
      )
    )
  prepared = [entry for group in groups for entry in group["preparedEntries"]]

  # Summed in the doubles the recording used, whose residue the adjustment must round away.
  movements: dict[str, float] = {}
  for line in (line for entry in prepared for line in entry["lines"]):
    movements[line["account_number"]] = movements.get(line["account_number"], 0.0) + float(line["debit_amount"]) - float(line["credit_amount"])
  closing = result_closing_movements_of(prepared, parsed["stats"]["fiscalYearEnd"], difference_account)
  adjustment = build_sie_migration_adjustment_entry(
    "fp-1", parsed, accounts, movements, [detail for group in groups for detail in group["skippedDetails"]], result_closing=closing
  )
  return {
    "parsed": recorded,
    "preview": generate_import_preview(parsed, mappings),
    "ib": {
      "lines": ib.lines,
      "roundingAdjustment": ib.rounding_adjustment,
      "fileImbalance": ib.file_imbalance,
      "excludedAccountsTotal": ib.excluded_accounts_total,
    },
    "opening": opening,
    "inOrder": in_order,
    "groups": groups,
    "ranges": compute_voucher_number_ranges(
      [{"sourceId": entry["sourceId"], "series": entry["series"], "targetNumber": index * 7 % 11 + 1} for index, entry in enumerate(prepared)]
    ),
    "movements": [[account, Decimal(repr(amount))] for account, amount in movements.items()],
    "closing": [list(row) for row in closing.items()],
    "adjustment": {"input": adjustment.input, "deltaAccounts": adjustment.delta_accounts, "warnings": adjustment.warnings},
  }


def test_sie_entries(parity_fixture: Any) -> None:
  cases = parity_fixture("import_export/sie_entries.expected.json.gz").cases
  for index, case in enumerate(cases):
    assert not parity_diff(_run(case.result["parsed"], case.args), case.result, f"case {index}", signed_zero=False)


def test_the_files_reach_every_way_out(parity_fixture: Any) -> None:
  results = [case.result for case in parity_fixture("import_export/sie_entries.expected.json.gz").cases]
  groups = [group for result in results for group in result["groups"]]
  prepared = [entry for group in groups for entry in group["preparedEntries"]]
  assert {detail["reason"] for group in groups for detail in group["skippedDetails"]} == {"unmapped", "zero_lines", "single_line", "unbalanced"}
  assert {entry["sourceType"] for entry in prepared} == {"import", "opening_balance"}
  assert any("numberGap" in entry for entry in prepared) and any("corrections" in entry for entry in prepared)
  assert any(result["closing"] for result in results) and any(result["adjustment"]["warnings"] for result in results)
  assert any("härledda" in (result["opening"] or {}).get("description", "") for result in results)
  assert any(line.get("dimensions") for result in results for line in (result["opening"] or {}).get("lines", []))
