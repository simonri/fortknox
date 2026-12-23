"""bookkeeping.api.16 part 2 against Node (docs/port/tools/parity/record_bookkeeping_api16_part2.py):
voucher-plausibility.ts over seeded verifikat, a voucher line's vat_code as expandVoucherLineVatCodes posts or refuses it,
and vat's getBoxForAccount (an owner value) over every four-digit account."""

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from typing import Any

import pytest
from api.bookkeeping import voucher_plausibility
from api.bookkeeping.vat_entries import chart_vat_treatments_of
from api.bookkeeping.voucher_line_vat_code import expand_voucher_line_vat_codes, names_reverse_charge_basis
from api.tests.bookkeeping.booking_template_fakes import fake_vat_treatment_stubs
from api.vat.moms_box_mapping import get_box_for_account


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_vat_treatment_stubs(monkeypatch)


def expand(lines: list[dict[str, Any]], rows: list[dict[str, Any]], names: Mapping[str, str] | None) -> Any:
  chart = chart_vat_treatments_of([r for r in rows if r["account_number"][0] in "456" and r["default_vat_treatment"] is not None])

  async def load_chart() -> Any:
    return chart

  async def load_names(accounts: Sequence[str]) -> dict[str, str]:
    assert names is not None
    return {a: names[a] for a in accounts if a in names}

  return asyncio.run(expand_voucher_line_vat_codes(lines, load_chart, None if names is None else load_names))


def test_voucher_plausibility_matches_ts(parity_fixture, assert_parity) -> None:
  def port(lines: list[dict[str, Any]]) -> dict[str, Any]:
    return {
      "warnings": voucher_plausibility.check_voucher_plausibility(lines),
      "booksPurchase": voucher_plausibility.books_purchase(lines),
      "movesOnly": voucher_plausibility.moves_only_between_own_accounts(lines),
      "settled": voucher_plausibility.invoice_settled(lines),
      "registersSupplier": voucher_plausibility.registers_invoice(lines, "supplier"),
      "registersCustomer": voucher_plausibility.registers_invoice(lines, "customer"),
    }

  assert_parity(port, parity_fixture("bookkeeping/api16_voucher_plausibility.expected.json.gz"))


def test_expand_voucher_line_vat_codes_matches_ts(parity_fixture, assert_parity) -> None:
  def port(lines: Any, rows: Any, names: Any) -> Any:
    result = expand(lines, rows, names)
    return result if result["ok"] else {"ok": False, "refusals": [asdict(r) for r in result["refusals"]]}

  assert_parity(port, parity_fixture("bookkeeping/api16_expand_vat_codes.expected.json.gz"))


def test_a_vat_code_posts_what_the_manual_verifikat_form_posts(parity_fixture) -> None:
  """voucher-line-vat-code-expand.test.ts's parity rule: whenever the server posts a code, the form posts the same."""
  compared = 0
  for case in parity_fixture("bookkeeping/api16_form_posts.expected.json.gz").cases:
    result = expand(*case.args, None)
    if not result["ok"]:
      continue
    compared += 1
    posted = [[ln["account_number"], float(ln["debit_amount"]), float(ln["credit_amount"]), ln.get("line_description") or None] for ln in result["lines"]]
    assert posted == [[account, float(debit), float(credit), text] for account, debit, credit, text in case.result], case.args
  assert compared > 1000


def test_names_reverse_charge_basis_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(names_reverse_charge_basis, parity_fixture("bookkeeping/api16_names_reverse_charge_basis.expected.json.gz"))


def test_get_box_for_account_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(get_box_for_account, parity_fixture("bookkeeping/api16_box_for_account.expected.json.gz"))
