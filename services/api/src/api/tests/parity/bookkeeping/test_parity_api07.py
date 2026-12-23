"""bookkeeping.api.07 against Accounted, recorded by docs/port/tools/parity/record_bookkeeping_api07.py:

- api.bookkeeping.proposal_lines (proposalLinesToFormLines);
- api.bookkeeping.slp_lines (generateSlpLines);
- api.bookkeeping.suggest_fiscal_period (computeSuggestedPeriod, suggestSeedDate, resolveCurrentPeriodId);
- api.bookkeeping.supplier_payment_lines (buildSupplierPaymentClearingLines) and
  api.bookkeeping.supplier_bank_match_entry (buildSupplierBankMatchLines, over the early-ported supplier-invoice
  payment builders);
- the owner value the chunk copied as a stub (RULINGS 1): api.reconciliation.service.RESIDUAL_KINDS, in key order.

The builders call ledger's, invoicing's, purchasing's and vat's still-stubbed helpers; those run as their TS bodies
(fake_while_stubbed via tests/bookkeeping/supplier_fakes.py) until the owners land.
"""

from typing import Any

import pytest
from api.bookkeeping.proposal_lines import proposal_lines_to_form_lines
from api.bookkeeping.slp_lines import generate_slp_lines
from api.bookkeeping.suggest_fiscal_period import compute_suggested_period, resolve_current_period_id, suggest_seed_date
from api.bookkeeping.supplier_bank_match_entry import build_supplier_bank_match_lines
from api.bookkeeping.supplier_payment_lines import build_supplier_payment_clearing_lines
from api.reconciliation.service import RESIDUAL_KINDS
from api.tests.bookkeeping.supplier_fakes import fake_supplier_owner_stubs
from api.tests.port_manifest import behind_pin


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_supplier_owner_stubs(monkeypatch)


def test_residual_kinds_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(lambda: [[k, v] for k, v in RESIDUAL_KINDS.items()], parity_fixture("bookkeeping/api07_residual_kinds.expected.json.gz"))


def test_proposal_lines_to_form_lines_matches_ts(parity_fixture, assert_parity) -> None:
  def form_lines(lines: list[dict[str, Any]], opts: dict[str, Any]) -> list[dict[str, Any]]:
    return proposal_lines_to_form_lines(lines, {k: v for k, v in opts.items() if v is not None})

  assert_parity(form_lines, parity_fixture("bookkeeping/proposal_form_lines.expected.json.gz"))


def test_generate_slp_lines_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(generate_slp_lines, parity_fixture("bookkeeping/slp_lines.expected.json.gz"))


def test_compute_suggested_period_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(compute_suggested_period, parity_fixture("bookkeeping/suggest_fiscal_period.expected.json.gz"))


def test_suggest_seed_date_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(suggest_seed_date, parity_fixture("bookkeeping/suggest_seed_date.expected.json.gz"))


def test_resolve_current_period_id_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(resolve_current_period_id, parity_fixture("bookkeeping/resolve_current_period_id.expected.json.gz"))


def test_build_supplier_payment_clearing_lines_matches_ts(parity_fixture, assert_parity) -> None:
  def clearing(args: dict[str, Any]) -> dict[str, Any]:
    return build_supplier_payment_clearing_lines(
      ap_sek=args["apSek"], bank_sek=args["bankSek"], payment_account=args["paymentAccount"], bank_fee_sek=args.get("bankFeeSek")
    )

  assert_parity(clearing, parity_fixture("bookkeeping/supplier_payment_clearing_lines.expected.json.gz"))


@behind_pin("files", "src/lib/bookkeeping/supplier-bank-match-entry.ts", "the chart's momskoder and the invoice-currency payable")
def test_build_supplier_bank_match_lines_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(build_supplier_bank_match_lines, parity_fixture("bookkeeping/supplier_bank_match_lines.expected.json.gz"))
