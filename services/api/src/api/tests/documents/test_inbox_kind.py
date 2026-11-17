"""src/lib/documents/__tests__/inbox-kind.test.ts against the Python port (the TS file itself runs verbatim against the
web copy, apps/web/src/lib/documents/inbox-kind.test.ts)."""

import pytest
from api.documents.inbox_kind import INBOX_KIND_FILTERS, matches_inbox_kind_filter, resolve_inbox_kind

KINDS = ["receipt", "supplier_invoice", "credit_note", "government_letter", "other"]


class TestResolveInboxKind:
  @pytest.mark.parametrize("kind", KINDS)
  def test_returns_the_ai_document_kind_when_there_is_no_sender_hint(self, kind: str) -> None:
    assert resolve_inbox_kind({"extracted_data": {"documentKind": kind}}) == kind
    assert resolve_inbox_kind({"kind_hint": None, "extracted_data": {"documentKind": kind}}) == kind

  def test_returns_null_when_nothing_is_classified(self) -> None:
    assert resolve_inbox_kind({}) is None
    assert resolve_inbox_kind({"extracted_data": None}) is None
    assert resolve_inbox_kind({"extracted_data": {}}) is None
    assert resolve_inbox_kind({"extracted_data": {"documentKind": None}}) is None

  def test_returns_null_for_a_document_kind_outside_the_vocabulary(self) -> None:
    assert resolve_inbox_kind({"extracted_data": {"documentKind": "parking_ticket"}}) is None
    assert resolve_inbox_kind({"kind_hint": "invoice"}) is None

  def test_lets_the_sender_hint_win_and_works_before_extraction(self) -> None:
    assert resolve_inbox_kind({"kind_hint": "supplier_invoice", "extracted_data": {"documentKind": "receipt"}}) == "supplier_invoice"
    assert resolve_inbox_kind({"kind_hint": "receipt", "extracted_data": {"documentKind": "supplier_invoice"}}) == "receipt"
    assert resolve_inbox_kind({"kind_hint": "receipt", "extracted_data": None}) == "receipt"

  def test_credit_notes(self) -> None:
    assert resolve_inbox_kind({"kind_hint": "supplier_invoice", "extracted_data": {"documentKind": "credit_note"}}) == "credit_note"
    assert resolve_inbox_kind({"kind_hint": "receipt", "extracted_data": {"documentKind": "credit_note"}}) == "receipt"
    neg = {"documentKind": "supplier_invoice", "totals": {"total": -1250, "subtotal": -1000, "vatAmount": -250}}
    assert resolve_inbox_kind({"extracted_data": neg}) == "credit_note"
    assert (
      resolve_inbox_kind({"extracted_data": {"documentKind": "supplier_invoice", "totals": {"total": 1250, "subtotal": -1000, "vatAmount": -250}}})
      == "credit_note"
    )
    assert resolve_inbox_kind({"kind_hint": "supplier_invoice", "extracted_data": {"totals": {"total": -1250}}}) == "credit_note"
    assert resolve_inbox_kind({"extracted_data": {"totals": {"subtotal": -1000, "vatAmount": -250, "total": -1250}}}) == "credit_note"
    assert resolve_inbox_kind({"extracted_data": {"totals": {"total": -1250}}}) is None
    assert resolve_inbox_kind({"extracted_data": {"documentKind": "receipt", "totals": {"total": -99, "subtotal": -79.2}}}) == "receipt"
    assert resolve_inbox_kind({"extracted_data": {"documentKind": "other", "totals": {"total": -5000}}}) == "other"
    assert (
      resolve_inbox_kind({"extracted_data": {"documentKind": "supplier_invoice", "totals": {"total": 1250, "subtotal": 1000, "vatAmount": 250}}})
      == "supplier_invoice"
    )


class TestMatchesInboxKindFilter:
  def test_filters(self) -> None:
    for kind in [*KINDS, None]:
      assert matches_inbox_kind_filter(kind, "all") is True  # type: ignore[arg-type]
    assert [matches_inbox_kind_filter(k, "supplier_invoice") for k in [*KINDS, None]] == [False, True, True, False, False, False]  # type: ignore[misc]
    assert [matches_inbox_kind_filter(k, "underlag") for k in [*KINDS, None]] == [True, False, False, True, True, False]  # type: ignore[misc]
    assert INBOX_KIND_FILTERS == ("all", "supplier_invoice", "underlag")
