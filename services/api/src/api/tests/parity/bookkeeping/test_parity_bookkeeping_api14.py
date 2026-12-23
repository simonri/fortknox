"""bookkeeping.api.14's pure functions against Node: the business events of `src/lib/bookkeeping/bank-line-business-events.ts`,
`invoice-business-events.ts` and `ledger-business-events.ts`, `mappingRuleAccount` of `bank-leg.ts`, `fxSettlementOutcome` of
`fx-settlement.ts` and the kinds of `src/lib/posting/kinds.ts`
(docs/port/tools/parity/record_bookkeeping_api14.py)."""

from typing import Any

import pytest
from api.bookkeeping import posting_port
from api.bookkeeping.bank_leg import mapping_rule_account
from api.bookkeeping.bank_line_business_events import bank_line_booking_business_event, inbox_item_booking_business_event, own_rows_storno_business_event
from api.bookkeeping.fx_settlement import fx_settlement_outcome
from api.bookkeeping.invoice_business_events import (
  InvoicePaymentLineFacts,
  credit_note_business_event,
  invoice_payment_business_event,
  invoice_registration_business_event,
)
from api.bookkeeping.ledger_business_events import (
  correction_business_events,
  manual_voucher_business_event,
  sandbox_seed_business_event,
  voucher_correction_business_event,
  voucher_storno_business_event,
)
from api.bookkeeping.posting_kinds import BUSINESS_EVENT_KIND_PATTERN, BUSINESS_EVENT_KINDS, KIND_BY_SOURCE_TYPE, KINDS_WITHOUT_SOURCE_TYPE
from api.bookkeeping.posting_kinds import is_business_event_kind, kind_for_source_type

_KEYS = {
  "linkBasis": "link_basis",
  "inboxItemId": "inbox_item_id",
  "documentId": "document_id",
  "settledAmount": "settled_amount",
  "entryDate": "entry_date",
  "sourceType": "source_type",
  "entryId": "entry_id",
  "occurredOn": "occurred_on",
  "mappingVersion": "mapping_version",
}


def _context(context: dict[str, Any]) -> dict[str, Any]:
  return {_KEYS[key]: value for key, value in context.items()}


def test_bank_line_booking_event_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("bookkeeping/api14_bank_line_booking_event.expected.json.gz")
  assert_parity(bank_line_booking_business_event, fixture, args=lambda a: [a[0], _context(a[1])])


def test_inbox_item_booking_event_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("bookkeeping/api14_inbox_item_booking_event.expected.json.gz")
  assert_parity(inbox_item_booking_business_event, fixture, args=lambda a: [a[0], a[1], _context(a[2])])


def test_own_rows_storno_event_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("bookkeeping/api14_own_rows_storno_event.expected.json.gz")
  assert_parity(own_rows_storno_business_event, fixture, args=lambda a: [a[0]["type"], a[0]["id"], a[1], a[2]])


def test_mapping_rule_account_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(mapping_rule_account, parity_fixture("bookkeeping/api14_mapping_rule_account.expected.json.gz"))


@pytest.fixture
def _mapping_version(monkeypatch: pytest.MonkeyPatch) -> None:
  """mappingVersion (a stub of bookkeeping.api.18) as the recording ran it: a build without a commit id."""
  sources = {"customerInvoice": "se.customer-invoice-lines", "customerPayment": "se.customer-payment-lines"}
  monkeypatch.setattr(posting_port, "mapping_version", lambda source: f"{sources[source]}@unversioned")


@pytest.mark.usefixtures("_mapping_version")
class TestInvoiceBusinessEvents:
  def test_registration_matches_ts(self, parity_fixture, assert_parity) -> None:
    def port(invoice: dict[str, Any], context: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
      return invoice_registration_business_event(invoice, _context(context), user_edited_lines=options["userEditedLines"])  # type: ignore[arg-type]

    assert_parity(port, parity_fixture("bookkeeping/api14_invoice_registration_event.expected.json.gz"))

  def test_credit_note_matches_ts(self, parity_fixture, assert_parity) -> None:
    assert_parity(
      credit_note_business_event, parity_fixture("bookkeeping/api14_credit_note_event.expected.json.gz"), args=lambda a: [a[0], _context(a[1])]
    )

  def test_payment_matches_ts(self, parity_fixture, assert_parity) -> None:
    def args(a: list[Any]) -> list[Any]:
      return [a[0], a[1], InvoicePaymentLineFacts(a[2]["paymentAccount"], a[2]["generated"], a[2]["bankLine"]), _context(a[3])]

    assert_parity(invoice_payment_business_event, parity_fixture("bookkeeping/api14_invoice_payment_event.expected.json.gz"), args=args)


class TestLedgerBusinessEvents:
  @pytest.mark.parametrize(
    ("port", "name"),
    [
      (manual_voucher_business_event, "manual_voucher_event"),
      (voucher_storno_business_event, "voucher_storno_event"),
      (voucher_correction_business_event, "voucher_correction_event"),
      (sandbox_seed_business_event, "sandbox_seed_event"),
    ],
    ids=lambda v: v if isinstance(v, str) else "",
  )
  def test_matches_ts(self, port: Any, name: str, parity_fixture, assert_parity) -> None:
    assert_parity(lambda args: port(**_context(args)), parity_fixture(f"bookkeeping/api14_{name}.expected.json.gz"))

  def test_the_events_of_a_correction_are_built_when_asked_for(self) -> None:
    basis: Any = {"link_basis": "user_created", "link_evidence": None}
    asked: list[str] = []

    def link_basis() -> Any:
      asked.append("basis")
      return basis

    events = correction_business_events(entry_id="je-1", occurred_on=lambda: "2026-05-02", link_basis=link_basis, mapping_version=lambda: "rule@1")
    assert asked == []
    assert events.storno_event() == voucher_storno_business_event(entry_id="je-1", occurred_on="2026-05-02", link_basis=basis)
    assert events.correction_event() == voucher_correction_business_event(
      entry_id="je-1", occurred_on="2026-05-02", link_basis=basis, mapping_version="rule@1"
    )


class TestPostingKinds:
  def test_kind_for_source_type_matches_ts(self, parity_fixture, assert_parity) -> None:
    fixture = parity_fixture("bookkeeping/api14_kind_for_source_type.expected.json.gz")
    assert_parity(kind_for_source_type, fixture)
    assert {case.args[0] for case in fixture.cases} >= set(KIND_BY_SOURCE_TYPE)

  def test_is_business_event_kind_matches_ts(self, parity_fixture, assert_parity) -> None:
    assert_parity(is_business_event_kind, parity_fixture("bookkeeping/api14_is_business_event_kind.expected.json.gz"))

  def test_every_kind_has_the_databases_shape_and_a_source_type_or_a_producer(self) -> None:
    assert all(BUSINESS_EVENT_KIND_PATTERN.search(kind) for kind in BUSINESS_EVENT_KINDS)
    assert set(KIND_BY_SOURCE_TYPE.values()) | set(KINDS_WITHOUT_SOURCE_TYPE) == set(BUSINESS_EVENT_KINDS)
    assert set(KIND_BY_SOURCE_TYPE.values()) & set(KINDS_WITHOUT_SOURCE_TYPE) == set()


def test_fx_settlement_outcome_matches_ts(parity_fixture, assert_parity) -> None:
  def port(*args: Any) -> dict[str, Any]:
    outcome = fx_settlement_outcome(*args)
    return {"outcome": outcome.outcome, "paidInInvoiceCurrency": outcome.paid_in_invoice_currency}

  assert_parity(port, parity_fixture("bookkeeping/api14_fx_settlement_outcome.expected.json.gz"))
