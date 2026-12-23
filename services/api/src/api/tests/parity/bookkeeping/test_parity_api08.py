"""bookkeeping.api.08 against Accounted, recorded by docs/port/tools/parity/record_bookkeeping_api08.py:

- api.bookkeeping.supplier_invoice_entries: build_supplier_invoice_registration_entry_input and
  create_supplier_credit_note_entry (the engine and the momskoder read replaced as the oracle replaces them:
  fetch_chart_vat_treatments answers the case's chart, find_fiscal_period answers the
  case's period id and records the date asked for, create_journal_entry returns its input), and the pure
  build_supplier_invoice_privately_paid_lines and largest_expense_account;
- api.bookkeeping.transaction_entries.build_transaction_entry_lines (a refusal compared by its message) and
  transaction_business_event;
- api.bookkeeping.supplier_payment_amounts: resolve_supplier_payment_sek (document_carried_sek answers the case's
  figure), supplier_payment_sek_input_issue;
- api.bookkeeping.vat_amount_override.apply_vat_amount_override (a refusal compared by its message);
- api.bookkeeping.template_library, template_groups and template_source_type.

The builders call ledger's, purchasing's and vat's still-stubbed helpers; those run as their TS bodies
(fake_while_stubbed via tests/bookkeeping/supplier_fakes.py) until the owners land.
"""

import asyncio
from collections.abc import Callable
from typing import Any
from uuid import uuid4

import pytest
from api.bookkeeping import chart_vat_treatments, engine, posting_port
from api.bookkeeping.supplier_invoice_entries import (
  build_supplier_invoice_privately_paid_lines,
  build_supplier_invoice_registration_entry_input,
  create_supplier_credit_note_entry,
  largest_expense_account,
)
from api.bookkeeping.supplier_payment_amounts import resolve_supplier_payment_sek, supplier_payment_sek_input_issue
from api.bookkeeping.template_groups import derive_library_category, group_for_account, library_template_group
from api.bookkeeping.template_library import apply_template, convert_library_to_booking_template, derive_template_lines_from_booking, get_template_scope
from api.bookkeeping.template_source_type import source_type_for_template_category
from api.bookkeeping.transaction_entries import build_transaction_entry_lines, transaction_business_event
from api.bookkeeping.vat_amount_override import apply_vat_amount_override
from api.bookkeeping.vat_entries import chart_vat_treatments_of
from api.documents import carried_sek
from api.tests.bookkeeping.supplier_fakes import fake_supplier_owner_stubs


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_supplier_owner_stubs(monkeypatch)


@pytest.fixture
def engine_state(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  state: dict[str, Any] = {"fiscal_period_id": None, "period_date": None, "momskoder": {}}

  async def find_fiscal_period(_session: Any, _company_id: Any, date: str) -> str | None:
    state["period_date"] = date
    return state["fiscal_period_id"]

  async def create_journal_entry(_session: Any, _company_id: Any, _user_id: Any, input_: dict[str, Any], *_: Any) -> dict[str, Any]:
    return input_

  async def fetch_chart_vat_treatments(_session: Any, _company_id: Any) -> dict[str, Any]:
    return state["momskoder"]

  monkeypatch.setattr(chart_vat_treatments, "fetch_chart_vat_treatments", fetch_chart_vat_treatments)
  monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)
  monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
  return state


def _chart(momskoder: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
  """The case's momskoder as fetch_chart_vat_treatments hands them over: rates in doubles."""
  return chart_vat_treatments_of([{"account_number": account, **code} for account, code in momskoder.items()])


def _with_engine(state: dict[str, Any], build: Callable[..., Any]) -> Callable[..., dict[str, Any]]:
  def call(
    fiscal_period_id: str | None,
    invoice: dict[str, Any],
    items: list[dict[str, Any]],
    supplier_type: str,
    supplier_name: str | None,
    momskoder: dict[str, Any],
    *args: Any,
  ) -> dict[str, Any]:
    state.update(fiscal_period_id=fiscal_period_id, period_date=None, momskoder=_chart(momskoder))
    input_ = asyncio.run(build(invoice, items, supplier_type, supplier_name, *args))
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


def test_supplier_credit_note_matches_ts(engine_state: dict[str, Any], parity_fixture, assert_parity) -> None:
  def build(invoice: Any, items: Any, supplier_type: str, supplier_name: str | None, payable: Any) -> Any:
    return create_supplier_credit_note_entry(None, "company-1", "user-1", invoice, items, supplier_type, supplier_name, payable)  # type: ignore[arg-type]

  call = _with_engine(engine_state, build)
  fixture = parity_fixture("bookkeeping/api08_supplier_credit_note.expected.json.gz")
  assert_parity(call, fixture)
  _assert_messages(call, fixture)


def test_privately_paid_lines_match_ts(parity_fixture, assert_parity) -> None:
  def build(invoice: Any, items: Any, liability: str, description: str, supplier_type: str | None, momskoder: Any) -> Any:
    options = {"supplierType": supplier_type, "chartVatTreatments": _chart(momskoder)}
    return build_supplier_invoice_privately_paid_lines(invoice, items, liability, description, options)

  assert_parity(build, parity_fixture("bookkeeping/api08_privately_paid_lines.expected.json.gz"))


def test_largest_expense_account_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(largest_expense_account, parity_fixture("bookkeeping/api08_largest_expense_account.expected.json.gz"))


def test_transaction_entry_lines_match_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("bookkeeping/api08_transaction_entry_lines.expected.json.gz")
  assert_parity(build_transaction_entry_lines, fixture)
  _assert_messages(build_transaction_entry_lines, fixture)


def test_transaction_business_event_matches_ts(monkeypatch: pytest.MonkeyPatch, parity_fixture, assert_parity) -> None:
  sources = {
    "category": "se.category-mapping",
    "bookingTemplate": "se.booking-template",
    "counterpartyTemplate": "counterparty-template",
    "mappingRule": "mapping-rule",
    "mappingEngine": "se.mapping-engine",
  }
  # mapping-version.ts is bookkeeping.api.18's.
  monkeypatch.setattr(posting_port, "mapping_version", lambda source, rubric_version=None: f"{sources[source]}@{rubric_version}")
  assert_parity(transaction_business_event, parity_fixture("bookkeeping/api08_transaction_business_event.expected.json.gz"))


def test_supplier_payment_sek_matches_ts(monkeypatch: pytest.MonkeyPatch, parity_fixture, assert_parity) -> None:
  document = str(uuid4())

  def resolve(invoice: dict[str, Any], payment: dict[str, Any], carried: dict[str, Any] | None) -> Any:
    async def document_carried_sek(*_args: Any) -> dict[str, Any] | None:
      return carried

    monkeypatch.setattr(carried_sek, "document_carried_sek", document_carried_sek)
    result = asyncio.run(resolve_supplier_payment_sek(None, document, {**invoice, "id": document}, payment))  # type: ignore[arg-type]
    # The TS leaves an absent difference undefined.
    return {key: value for key, value in result.items() if value is not None}

  assert_parity(resolve, parity_fixture("bookkeeping/api08_supplier_payment_sek.expected.json.gz"))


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
