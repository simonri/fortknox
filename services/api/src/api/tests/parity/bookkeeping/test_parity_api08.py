"""bookkeeping.api.08 against Accounted, recorded by docs/port/tools/parity/record_bookkeeping_api08.py:

- api.bookkeeping.supplier_invoice_entries: build_supplier_invoice_registration_entry_input and
  create_supplier_credit_note_entry (the engine replaced as the oracle replaces it: find_fiscal_period answers the
  case's period id and records the date asked for, create_journal_entry returns its input), and the pure
  build_supplier_invoice_privately_paid_lines and largest_expense_account;
- api.bookkeeping.transaction_entries.build_domestic_expense_lines;
- api.bookkeeping.supplier_payment_amounts: prorate_supplier_payment_sek, supplier_payment_sek_input_issue;
- api.bookkeeping.vat_amount_override.apply_vat_amount_override (a refusal compared by its message);
- api.bookkeeping.template_library, template_groups and template_source_type.

The builders call ledger's, purchasing's and vat's still-stubbed helpers; those run as their TS bodies
(fake_while_stubbed via tests/bookkeeping/supplier_fakes.py) until the owners land.
"""

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from api.bookkeeping import engine
from api.bookkeeping.supplier_invoice_entries import (
  build_supplier_invoice_privately_paid_lines,
  build_supplier_invoice_registration_entry_input,
  create_supplier_credit_note_entry,
  largest_expense_account,
)
from api.bookkeeping.supplier_payment_amounts import prorate_supplier_payment_sek, supplier_payment_sek_input_issue
from api.bookkeeping.template_groups import derive_library_category, group_for_account, library_template_group
from api.bookkeeping.template_library import apply_template, convert_library_to_booking_template, derive_template_lines_from_booking, get_template_scope
from api.bookkeeping.template_source_type import source_type_for_template_category
from api.bookkeeping.transaction_entries import build_domestic_expense_lines
from api.bookkeeping.vat_amount_override import apply_vat_amount_override
from api.tests.bookkeeping.supplier_fakes import fake_supplier_owner_stubs

# The fixture was recorded at the previous pin (b0b481b9d); ledger.delta.02 brought currency-utils.ts to the f55bc8614
# pin (sekOfForeign: one decimal öre rounding of amount x rate, roundOre on a stored SEK amount), which moves foreign
# amounts on a half öre. bookkeeping re-records it at its delta (FOLLOWUPS).
STALE_PIN = "bookkeeping fixture recorded at b0b481b9d; currency-utils is at the f55bc8614 pin until bookkeeping re-records it"


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_supplier_owner_stubs(monkeypatch)


@pytest.fixture
def engine_state(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  state: dict[str, Any] = {"fiscal_period_id": None, "period_date": None}

  async def find_fiscal_period(_session: Any, _company_id: Any, date: str) -> str | None:
    state["period_date"] = date
    return state["fiscal_period_id"]

  async def create_journal_entry(_session: Any, _company_id: Any, _user_id: Any, input_: dict[str, Any]) -> dict[str, Any]:
    return input_

  monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)
  monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
  return state


def _with_engine(state: dict[str, Any], build: Callable[..., Any]) -> Callable[..., dict[str, Any]]:
  def call(fiscal_period_id: str | None, invoice: dict[str, Any], items: list[dict[str, Any]], supplier_type: str, supplier_name: str | None) -> dict[str, Any]:
    state["fiscal_period_id"] = fiscal_period_id
    state["period_date"] = None
    input_ = asyncio.run(build(invoice, items, supplier_type, supplier_name))
    return {"periodDate": state["period_date"], "input": input_}

  return call


def _assert_messages(call: Callable[..., Any], fixture: Any) -> None:
  """assert_parity only checks that a refusal raises; the message is user-visible text, so compare it too."""
  refusals = [case for case in fixture.cases if type(case.result).__name__ == "Throws"]
  assert refusals
  wrong = []
  for case in refusals:
    try:
      call(*case.args)
    except Exception as exc:
      if str(exc) != case.result.message:
        wrong.append(f"{case.args!r}: expected {case.result.message!r}, got {str(exc)!r}")
    else:
      wrong.append(f"{case.args!r}: expected a raise ({case.result.message!r})")
  assert not wrong, "\n".join(wrong[:10])


def test_supplier_registration_matches_ts(engine_state: dict[str, Any], parity_fixture, assert_parity) -> None:
  def build(invoice: Any, items: Any, supplier_type: str, supplier_name: str | None) -> Any:
    return build_supplier_invoice_registration_entry_input(None, "company-1", invoice, items, supplier_type, supplier_name)  # type: ignore[arg-type]

  call = _with_engine(engine_state, build)
  fixture = parity_fixture("bookkeeping/api08_supplier_registration.expected.json.gz")
  assert_parity(call, fixture)
  _assert_messages(call, fixture)


@pytest.mark.xfail(strict=True, reason=STALE_PIN)
def test_supplier_credit_note_matches_ts(engine_state: dict[str, Any], parity_fixture, assert_parity) -> None:
  def build(invoice: Any, items: Any, supplier_type: str, supplier_name: str | None) -> Any:
    return create_supplier_credit_note_entry(None, "company-1", "user-1", invoice, items, supplier_type, supplier_name)  # type: ignore[arg-type]

  call = _with_engine(engine_state, build)
  fixture = parity_fixture("bookkeeping/api08_supplier_credit_note.expected.json.gz")
  assert_parity(call, fixture)
  _assert_messages(call, fixture)


def test_privately_paid_lines_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(build_supplier_invoice_privately_paid_lines, parity_fixture("bookkeeping/api08_privately_paid_lines.expected.json.gz"))


def test_largest_expense_account_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(largest_expense_account, parity_fixture("bookkeeping/api08_largest_expense_account.expected.json.gz"))


def test_domestic_expense_lines_match_ts(parity_fixture, assert_parity) -> None:
  def domestic(amount: Any, expense_account: str, description: str, vat_rate: Any, bank_account: str | None) -> Any:
    kwargs: dict[str, Any] = {}
    if vat_rate is not None:
      kwargs["vat_rate"] = float(vat_rate)
    if bank_account is not None:
      kwargs["bank_account"] = bank_account
    return build_domestic_expense_lines(amount, expense_account, description, **kwargs)

  assert_parity(domestic, parity_fixture("bookkeeping/api08_domestic_expense_lines.expected.json.gz"))


def test_prorate_supplier_payment_sek_matches_ts(parity_fixture, assert_parity) -> None:
  def prorate(opts: dict[str, Any]) -> Any:
    return prorate_supplier_payment_sek(amount=opts["amount"], remaining=opts["remaining"], remaining_sek=opts["remainingSek"])

  assert_parity(prorate, parity_fixture("bookkeeping/api08_prorate_supplier_payment_sek.expected.json.gz"))


def test_supplier_payment_sek_input_issue_matches_ts(parity_fixture, assert_parity) -> None:
  def issue(opts: dict[str, Any]) -> Any:
    return supplier_payment_sek_input_issue(
      currency=opts["currency"], amount_sek=opts["amountSek"], exchange_rate_difference=opts["exchangeRateDifference"], has_lines=bool(opts["hasLines"])
    )

  assert_parity(issue, parity_fixture("bookkeeping/api08_supplier_payment_sek_input_issue.expected.json.gz"))


def test_vat_amount_override_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("bookkeeping/api08_vat_amount_override.expected.json.gz")
  assert_parity(apply_vat_amount_override, fixture)
  _assert_messages(apply_vat_amount_override, fixture)


def test_apply_template_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(apply_template, parity_fixture("bookkeeping/api08_apply_template.expected.json.gz"))


def test_derive_template_lines_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(derive_template_lines_from_booking, parity_fixture("bookkeeping/api08_derive_template_lines.expected.json.gz"))


def test_convert_library_template_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(convert_library_to_booking_template, parity_fixture("bookkeeping/api08_convert_library_template.expected.json.gz"))


def test_template_scope_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(get_template_scope, parity_fixture("bookkeeping/api08_template_scope.expected.json.gz"))


def test_group_for_account_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(group_for_account, parity_fixture("bookkeeping/api08_group_for_account.expected.json.gz"))


def test_library_template_group_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(library_template_group, parity_fixture("bookkeeping/api08_library_template_group.expected.json.gz"))


def test_derive_library_category_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(derive_library_category, parity_fixture("bookkeeping/api08_derive_library_category.expected.json.gz"))


def test_template_source_type_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(source_type_for_template_category, parity_fixture("bookkeeping/api08_template_source_type.expected.json.gz"))
