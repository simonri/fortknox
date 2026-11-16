"""Golden parity for lib/bookkeeping/booking-templates.ts and lib/bookkeeping/booking-mode.ts (bookkeeping.api.03).

Recorded by docs/port/tools/parity/record_bookkeeping_booking_templates.py through
bookkeeping_booking_templates_oracle.ts: the catalogue key for key, the groups, the lookups, searchTemplates over every
keyword word, name and account prefix, the curated lists, validateTemplateForEntity for every template x form,
findMatchingTemplates over every keyword and MCC in both signs and the noise phrases, buildMappingResultFromTemplate
for every template x form x amount x VAT registration plus FX and override cases, stripBankNoise, and every
booking-mode.ts export. ledger's resolveSekAmount is faked with its TS body while it is a stub.
"""

from typing import Any

import pytest
from api.bookkeeping import booking_mode
from api.bookkeeping.booking_templates import (
  BOOKING_TEMPLATES,
  build_mapping_result_from_template,
  find_matching_templates,
  get_advanced_templates,
  get_common_templates,
  get_template_by_id,
  get_template_groups,
  get_templates_by_group,
  get_templates_by_mcc,
  search_templates,
  strip_bank_noise,
  validate_template_for_entity,
)
from api.common.js_error import UNDEFINED as JS_UNDEFINED
from api.tests.bookkeeping.booking_template_fakes import fake_currency_owner_stubs
from api.tests.parity.conftest import UNDEFINED


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_currency_owner_stubs(monkeypatch)


def _undefined(value: Any) -> bool:
  """The recording's `undefined` (by identity, or by kind when pytest loaded the parity conftest under a second
  module name)."""
  return value is UNDEFINED or type(value).__name__ == type(UNDEFINED).__name__ and repr(value) == "UNDEFINED"


def _js(value: Any) -> Any:
  """A recorded argument as the port reads it: `undefined` is the JS sentinel, and an object key holding undefined is
  left out (every reader here treats the two alike)."""
  if _undefined(value):
    return JS_UNDEFINED
  if isinstance(value, dict):
    return {k: _js(v) for k, v in value.items() if not _undefined(v)}
  if isinstance(value, list):
    return [_js(v) for v in value]
  return value


def _opt(value: Any) -> Any:
  """An optional TS parameter: undefined is the Python default (None)."""
  return None if _undefined(value) or value is JS_UNDEFINED else value


def _ids(templates: list[Any]) -> list[str]:
  return [t["id"] for t in templates]


def _fx(name: str) -> str:
  return f"bookkeeping/{name}.expected.json.gz"


def test_catalogue(parity_fixture, assert_parity) -> None:
  assert_parity(lambda: list(BOOKING_TEMPLATES), parity_fixture(_fx("booking_templates_catalogue")))


def test_groups(parity_fixture, assert_parity) -> None:
  assert_parity(lambda: [{**g, "templates": _ids(g["templates"])} for g in get_template_groups()], parity_fixture(_fx("booking_templates_groups")))


def test_by_group(parity_fixture, assert_parity) -> None:
  assert_parity(lambda group: _ids(get_templates_by_group(group)), parity_fixture(_fx("booking_templates_by_group")))


def test_by_mcc(parity_fixture, assert_parity) -> None:
  assert_parity(lambda mcc: _ids(get_templates_by_mcc(mcc)), parity_fixture(_fx("booking_templates_by_mcc")))


def test_by_id(parity_fixture, assert_parity) -> None:
  def by_id(template_id: str) -> str | None:
    t = get_template_by_id(template_id)
    return t["id"] if t else None

  assert_parity(by_id, parity_fixture(_fx("booking_templates_by_id")))


def test_search(parity_fixture, assert_parity) -> None:
  assert_parity(lambda query, form: _ids(search_templates(query, _opt(form))), parity_fixture(_fx("booking_templates_search")))


def test_common_and_advanced(parity_fixture, assert_parity) -> None:
  assert_parity(lambda form, d: _ids(get_common_templates(_opt(form), _opt(d))), parity_fixture(_fx("booking_templates_common")))
  assert_parity(lambda form, d: _ids(get_advanced_templates(_opt(form), _opt(d))), parity_fixture(_fx("booking_templates_advanced")))


def test_validate(parity_fixture, assert_parity) -> None:
  def validate(template_id: str, form: Any) -> Any:
    t = get_template_by_id(template_id)
    assert t is not None
    return validate_template_for_entity(t, form)

  assert_parity(validate, parity_fixture(_fx("booking_templates_validate")))


def test_match(parity_fixture, assert_parity) -> None:
  def match(transaction: dict[str, Any], form: Any) -> list[dict[str, Any]]:
    return [{"id": m["template"]["id"], "confidence": m["confidence"]} for m in find_matching_templates(_js(transaction), _opt(form))]

  assert_parity(match, parity_fixture(_fx("booking_templates_match")))


def test_mapping(parity_fixture, assert_parity) -> None:
  def mapping(template_id: str, overrides: dict[str, Any], transaction: dict[str, Any], form: Any, registered: Any) -> Any:
    t = get_template_by_id(template_id)
    assert t is not None
    return build_mapping_result_from_template({**t, **_js(overrides)}, _js(transaction), form, _opt(registered))

  assert_parity(mapping, parity_fixture(_fx("booking_templates_mapping")))


def test_strip_bank_noise(parity_fixture, assert_parity) -> None:
  assert_parity(strip_bank_noise, parity_fixture(_fx("booking_templates_strip_bank_noise")))


def test_booking_mode(parity_fixture, assert_parity) -> None:
  assert_parity(lambda s: booking_mode.books_invoices_on_issue(_opt(_js(s))), parity_fixture(_fx("booking_mode_books_invoices_on_issue")))
  assert_parity(lambda s: booking_mode.invoice_booking_moment(_opt(_js(s))), parity_fixture(_fx("booking_mode_invoice_booking_moment")))

  def block(opts: dict[str, Any]) -> Any:
    o = _js(opts)
    return booking_mode.cash_partial_block_reason(
      invoice_already_booked=o["invoiceAlreadyBooked"],
      accounting_method=o["accountingMethod"],
      prior_paid_amount=o.get("priorPaidAmount"),
      pays_remaining_in_full=o["paysRemainingInFull"],
    )

  assert_parity(block, parity_fixture(_fx("booking_mode_cash_partial_block_reason")))
  assert_parity(
    lambda method, original: booking_mode.credit_note_needs_journal_entry(method, _opt(_js(original))),
    parity_fixture(_fx("booking_mode_credit_note_needs_journal_entry")),
  )
  assert_parity(
    lambda method, original: booking_mode.supplier_credit_note_needs_journal_entry(method, _opt(_js(original))),
    parity_fixture(_fx("booking_mode_supplier_credit_note_needs_journal_entry")),
  )
