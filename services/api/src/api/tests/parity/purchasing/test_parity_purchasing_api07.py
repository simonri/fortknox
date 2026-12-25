"""Parity of purchasing.api.07 with Accounted (recorded by docs/port/tools/parity/record_purchasing_api07.py):
lib/bankgiro/domestic-account.ts, which has no test of its own in Accounted, the attest settings' two request bodies,
copied from lib/operations/supplier-invoice-attest.ts (agent.api.23's) into attest_inputs.py, the moms of an utlägg and the
purchase category search."""

from typing import Any, Literal

import pytest
from api.common.zod import safe_parse, zod_output
from api.expenses import expense_claim_vat
from api.money import from_double
from api.payment_files import domestic_account
from api.salary.payment import bank_account
from api.supplier_invoices.attest_inputs import AttestPolicyInput, AttestSubstituteInput
from api.supplier_invoices.purchase_category_names import load_purchase_category_names
from api.supplier_invoices.purchase_category_search import build_purchase_category_search_index, fold_search_text, search_purchase_categories
from api.tests.banking import conftest as banking_conftest
from api.tests.ledger import owner_fakes
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.tenancy.owner_fakes import normalize_vat_number
from api.vat import service as vat


def _resolve(clearing: str | None, account: str | None) -> dict[str, Any]:
  resolved = domestic_account.resolve_domestic_bank_account(clearing, account)
  return {"accountDigits" if key == "account_digits" else key: value for key, value in resolved.items()}


EXPORTS = [
  ("normalize_bank_number", domestic_account.normalize_bank_number),
  ("is_valid_clearing", domestic_account.is_valid_clearing),
  ("is_payable_account_for", domestic_account.is_payable_account_for),
  ("resolve_domestic_bank_account", _resolve),
]


@pytest.mark.parametrize(("name", "fn"), EXPORTS, ids=[n for n, _ in EXPORTS])
def test_domestic_account_matches_ts(name: str, fn: Any, parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(fn, parity_fixture(f"purchasing/{name}.expected.json.gz"))


def test_salary_reads_the_kernels_rule() -> None:
  assert bank_account.resolve_domestic_bank_account is domestic_account.resolve_domestic_bank_account


def _parse_attest_body(schema: str, body: Any) -> Any:
  parsed = safe_parse({"policy": AttestPolicyInput, "substitute": AttestSubstituteInput}[schema], body)
  if parsed.error is None:
    return {"data": zod_output(parsed.data)}
  return {"issues": [[".".join(str(p) for p in issue.path), issue.message] for issue in parsed.error.issues]}


def test_the_attest_settings_bodies_match_ts(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(_parse_attest_body, parity_fixture("purchasing/parse_attest_body.expected.json.gz"))


def test_the_reverse_charge_lines_of_an_utlagg_match_ts(parity_fixture: Any, assert_parity: Any, monkeypatch: pytest.MonkeyPatch) -> None:
  # The momskod rule reads the vat module's treatments.
  owner_fakes.install(monkeypatch)
  banking_conftest.install(monkeypatch)

  def lines(base: Any, kind: Any, account: str, row: Any) -> Any:
    booked = expense_claim_vat.expense_claim_reverse_charge_lines(base, kind, account, row)
    return booked and [{key: from_double(value) if isinstance(value, float) else value for key, value in line.items()} for line in booked]

  assert_parity(lines, parity_fixture("purchasing/expense_claim_reverse_charge_lines.expected.json.gz"))


def test_the_answer_a_receipt_gives_matches_ts(parity_fixture: Any, assert_parity: Any, monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, vat, "normalize_vat_number", normalize_vat_number)
  # No recorded receipt has an address, so no Swedish number sits beside one abroad.
  fake_if_stubbed(monkeypatch, vat, "swedish_vat_number_abroad", lambda _identity: None)

  def answer(receipt: dict[str, Any]) -> Any:
    return expense_claim_vat.vat_case_from_receipt(currency=receipt["currency"], vat_amount=receipt["vatAmount"], seller_vat_number=receipt["sellerVatNumber"])

  assert_parity(answer, parity_fixture("purchasing/vat_case_from_receipt.expected.json.gz"))


def test_fold_search_text_matches_ts(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(fold_search_text, parity_fixture("purchasing/fold_search_text.expected.json.gz"))


def test_the_category_search_matches_ts(parity_fixture: Any, assert_parity: Any) -> None:
  locales: tuple[Literal["sv", "en"], ...] = ("sv", "en")
  indexes = {locale: build_purchase_category_search_index(load_purchase_category_names(locale)) for locale in locales}

  def search(locale: Literal["sv", "en"], query: str) -> Any:
    return search_purchase_categories(indexes[locale], query)

  assert_parity(search, parity_fixture("purchasing/search_purchase_categories.expected.json.gz"))
