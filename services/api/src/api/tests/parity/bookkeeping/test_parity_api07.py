"""bookkeeping.api.07 against Accounted, recorded by docs/port/tools/parity/record_bookkeeping_api07.py:

- api.bookkeeping.proposal_lines (computeProposalLines, proposalLinesToFormLines, staticTemplateToFormLines);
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
from api.bookkeeping.booking_templates import get_template_by_id
from api.bookkeeping.proposal_lines import compute_proposal_lines, proposal_lines_to_form_lines, static_template_to_form_lines
from api.bookkeeping.slp_lines import generate_slp_lines
from api.bookkeeping.suggest_fiscal_period import compute_suggested_period, resolve_current_period_id, suggest_seed_date
from api.bookkeeping.supplier_bank_match_entry import build_supplier_bank_match_lines
from api.bookkeeping.supplier_payment_lines import build_supplier_payment_clearing_lines
from api.reconciliation.service import RESIDUAL_KINDS
from api.tests.bookkeeping.supplier_fakes import fake_supplier_owner_stubs

# Recorded at b0b481b9d. Their TS (computeProposalLines, staticTemplateToFormLines) is gone at the pin, so they cannot be
# re-recorded: bookkeeping.delta.18 brought the category and static-template branches to the mapping builders' f55bc8614
# bookings (a refund reverses the category, 6072, the gross split to the öre), and bookkeeping.delta.21 removes the functions
# with these tests. test_proposal_lines.py holds the category branch to the posting path meanwhile.
STALE_PIN = "recorded at b0b481b9d; the proposal lines follow category-mapping.ts and booking-templates.ts at f55bc8614 (bookkeeping.delta.21)"


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_supplier_owner_stubs(monkeypatch)


def test_residual_kinds_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(lambda: [[k, v] for k, v in RESIDUAL_KINDS.items()], parity_fixture("bookkeeping/api07_residual_kinds.expected.json.gz"))


@pytest.mark.xfail(strict=True, reason=STALE_PIN)
def test_compute_proposal_lines_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(compute_proposal_lines, parity_fixture("bookkeeping/proposal_lines.expected.json.gz"))


@pytest.mark.xfail(strict=True, reason=STALE_PIN)
def test_proposal_lines_to_form_lines_matches_ts(parity_fixture, assert_parity) -> None:
  def form_lines(input_: dict[str, Any], opts: dict[str, Any]) -> list[dict[str, Any]]:
    return proposal_lines_to_form_lines(compute_proposal_lines(input_), {k: v for k, v in opts.items() if v is not None})

  assert_parity(form_lines, parity_fixture("bookkeeping/proposal_form_lines.expected.json.gz"))


@pytest.mark.xfail(strict=True, reason=STALE_PIN)
def test_static_template_to_form_lines_matches_ts(parity_fixture, assert_parity) -> None:
  def static_template(template_id: str, total: Any, entity_type: str | None) -> list[dict[str, Any]]:
    template = get_template_by_id(template_id)
    assert template is not None
    return static_template_to_form_lines(template, total, entity_type)

  assert_parity(static_template, parity_fixture("bookkeeping/proposal_static_template.expected.json.gz"))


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


def test_build_supplier_bank_match_lines_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(build_supplier_bank_match_lines, parity_fixture("bookkeeping/supplier_bank_match_lines.expected.json.gz"))
