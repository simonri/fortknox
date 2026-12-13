"""Port of src/lib/documents/__tests__/underlag-bank-candidates.test.ts (12): the one ranking behind the inbox match
picker and Bokför direkt (useUnderlagBankCandidates), and the candidates an agent is handed. Keys are snake_cased."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from api.documents.core_receipt_matcher import FALLBACK_CONFIDENCE_FACTOR, calculate_match_confidence
from api.documents.underlag_bank_candidates import (
  UNDERLAG_MATCH_DATE_TOLERANCE_DAYS,
  rank_bank_rows_for_underlag,
  underlag_payment_facts,
  underlag_total_sek,
)


def row(**over: Any) -> dict[str, Any]:
  return {
    "date": "2026-09-10",
    "description": "Kortköp",
    "merchant_name": None,
    "amount": -100,
    "currency": "SEK",
    "amount_sek": None,
    "exchange_rate": None,
    **over,
  }


TODAY = datetime(2026, 9, 10, tzinfo=UTC)


class TestUnderlagPaymentFacts:
  def test_reads_total_currency_date_and_supplier(self) -> None:
    facts = underlag_payment_facts(
      {"totals": {"total": 250}, "invoice": {"currency": " eur ", "invoiceDate": "2026-09-01"}, "supplier": {"name": "Acme AB"}}
    )
    assert facts["total"] == 250
    assert facts["currency"] == "EUR"
    assert facts["invoice_date"] == "2026-09-01"
    assert facts["supplier"] == "Acme AB"

  def test_demotes_a_total_promoted_from_a_prominent_amount_to_the_fallback_amounts(self) -> None:
    facts = underlag_payment_facts(
      {
        "totals": {"total": 250},
        "totalSource": "prominent",
        "prominentAmounts": [{"amount": 250, "label": "Att betala"}, {"amount": 0, "label": None}],
      }
    )
    assert facts["total"] is None
    assert facts["prominent_amounts"] == [{"amount": 250, "label": "Att betala"}]

  def test_drops_an_unreadable_date_and_defaults_the_currency_to_sek(self) -> None:
    facts = underlag_payment_facts({"invoice": {"invoiceDate": "igår"}})
    assert facts["invoice_date"] is None
    assert facts["currency"] == "SEK"


class TestUnderlagTotalSek:
  def test_is_the_total_on_sek_the_rate_converted_total_on_a_priced_foreign_underlag_else_null(self) -> None:
    sek = underlag_payment_facts({"totals": {"total": 100}})
    eur = underlag_payment_facts({"totals": {"total": 100}, "invoice": {"currency": "EUR"}})
    assert underlag_total_sek(sek, None) == 100
    assert underlag_total_sek(eur, Decimal("11.234")) == Decimal("1123.40")
    assert underlag_total_sek(eur, None) is None


FACTS = underlag_payment_facts(
  {"totals": {"total": 100}, "invoice": {"currency": "SEK", "invoiceDate": "2026-09-10"}, "supplier": {"name": "Acme AB"}}
)


class TestRankBankRowsForUnderlag:
  def test_scores_with_the_receipt_matcher_at_the_120_day_ranking_tolerance(self) -> None:
    [ranked] = rank_bank_rows_for_underlag([row(id="a", description="ACME AB", amount=-100)], FACTS, None, TODAY)
    expected = calculate_match_confidence(0, 0, 1, UNDERLAG_MATCH_DATE_TOLERANCE_DAYS)
    assert ranked["confidence"] == expected.confidence
    assert ranked["reasons"] == expected.match_reasons

  def test_puts_the_exact_amount_and_supplier_first_best_match_first(self) -> None:
    ranked = rank_bank_rows_for_underlag(
      [
        row(id="far", description="Annat", amount=-3000, date="2026-05-01"),
        row(id="right", description="ACME AB", amount=-100),
        row(id="near", description="Annat", amount=-100),
      ],
      FACTS,
      None,
      TODAY,
    )
    assert [r["row"]["id"] for r in ranked] == ["right", "near", "far"]

  def test_has_no_amount_signal_for_a_foreign_underlag_with_no_rate_yet(self) -> None:
    eur = underlag_payment_facts({"totals": {"total": 750}, "invoice": {"currency": "EUR", "invoiceDate": "2026-09-10"}})
    [ranked] = rank_bank_rows_for_underlag([row(id="a", amount=-750)], eur, None, TODAY)
    assert "Exakt belopp" not in ranked["reasons"]

  def test_compares_a_foreign_underlag_through_sek_once_the_rate_is_known_and_hints_the_foreign_row_in_kronor(self) -> None:
    eur = underlag_payment_facts({"totals": {"total": 100}, "invoice": {"currency": "EUR", "invoiceDate": "2026-09-10"}})
    [sek_row] = rank_bank_rows_for_underlag([row(id="a", amount=-1150)], eur, Decimal("11.5"), TODAY)
    assert "Exakt belopp" in sek_row["reasons"]
    [usd_row] = rank_bank_rows_for_underlag(
      [row(id="b", amount=-10, currency="usd", amount_sek=Decimal("-104.37"))], eur, Decimal("11.5"), TODAY
    )
    assert usd_row["currency"] == "USD"
    assert usd_row["amount_sek"] == Decimal("-104.37")

  def test_discounts_a_match_on_a_printed_amount_when_the_document_has_no_total(self) -> None:
    no_total = underlag_payment_facts({"prominentAmounts": [{"amount": 100, "label": None}], "invoice": {"invoiceDate": "2026-09-10"}})
    [ranked] = rank_bank_rows_for_underlag([row(id="a", amount=-100)], no_total, None, TODAY)
    full = calculate_match_confidence(0, 0, 0, UNDERLAG_MATCH_DATE_TOLERANCE_DAYS)
    assert ranked["confidence"] == pytest.approx(full.confidence * FALLBACK_CONFIDENCE_FACTOR, abs=0.005)

  def test_anchors_the_date_score_on_today_when_the_underlag_has_no_date(self) -> None:
    undated = underlag_payment_facts({"totals": {"total": 100}})
    [ranked] = rank_bank_rows_for_underlag([row(id="a", date="2026-09-10")], undated, None, TODAY)
    assert "Exakt datum" in ranked["reasons"]


ROWS = [
  row(id="out", amount=-430, description="TAXI STOCKHOLM K3667"),
  row(id="in", amount=15000, description="Inbetalning kund 1043"),
]


class TestTheMoneyGoesTheWayTheDocumentSays:
  def test_never_offers_a_purchase_receipt_or_invoice_an_incoming_payment(self) -> None:
    for document_kind in ("receipt", "supplier_invoice"):
      facts = underlag_payment_facts({"documentKind": document_kind, "totals": {"total": 430}, "supplier": {"name": "Taxi Stockholm"}})
      assert facts["direction"] == "out"
      assert [r["row"]["id"] for r in rank_bank_rows_for_underlag(ROWS, facts, None, TODAY)] == ["out"]

  def test_offers_a_credit_note_or_a_refund_below_zero_only_money_coming_in(self) -> None:
    credit = underlag_payment_facts({"documentKind": "credit_note", "totals": {"total": -500}})
    assert [r["row"]["id"] for r in rank_bank_rows_for_underlag(ROWS, credit, None, TODAY)] == ["in"]
    refund = underlag_payment_facts({"documentKind": "receipt", "totals": {"total": -430}})
    assert refund["direction"] == "in"
    assert [r["row"]["id"] for r in rank_bank_rows_for_underlag(ROWS, refund, None, TODAY)] == ["in"]

  def test_a_document_that_says_neither_keeps_rows_of_both_signs(self) -> None:
    unknown = underlag_payment_facts({"totals": {"total": 430}})
    assert unknown["direction"] is None
    assert len(rank_bank_rows_for_underlag(ROWS, unknown, None, TODAY)) == 2
