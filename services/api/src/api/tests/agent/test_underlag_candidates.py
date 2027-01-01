"""Port of src/lib/agent-context/__tests__/underlag-candidates.test.ts. find_underlag_candidates over real rows is in
tests/integrity/test_pg_inbox_item_open_doors.py."""

import math
from typing import Any

import pytest
from api.agent.context.underlag_candidates import CANDIDATE_MIN_CONFIDENCE, score_underlag_candidates
from api.common.js_json import js_stringify


def extraction(
  supplier: str | None = None, date: str | None = None, total: float | None = None, currency: str = "SEK", prominent: list[Any] | None = None, **rest: Any
) -> dict[str, Any]:
  return {
    "supplier": {"name": supplier},
    "invoice": {"invoiceDate": date, "currency": currency},
    "totals": {"subtotal": None, "vatAmount": None, "total": total},
    "prominentAmounts": prominent,
    **rest,
  }


def item(item_id: str, extracted: dict[str, Any], channel_context: dict[str, Any] | None = None) -> dict[str, Any]:
  return {"id": item_id, "document_id": f"doc-{item_id}", "extracted_data": extracted, "channel_context": channel_context}


TX: dict[str, Any] = {
  "id": "tx-1",
  "date": "2026-05-12",
  "description": "ESPRESSO HOUSE 1234 STOCKHOLM",
  "merchant_name": "Espresso House",
  "amount": -184,
  "currency": "SEK",
  "amount_sek": None,
  "exchange_rate": None,
}
AVGIFT = {**TX, "description": "AVGIFT", "merchant_name": None, "amount": -2500, "date": "2026-08-26"}


def ids(candidates: list[dict[str, Any]]) -> list[str]:
  return [candidate["inbox_item_id"] for candidate in candidates]


class TestScoreUnderlagCandidates:
  def test_surfaces_an_unmatched_whatsapp_receipt_that_matches_the_transaction(self) -> None:
    answers = {"channel": "whatsapp", "representation": {"participants": [{"name": "Anna Berg", "company": "Volvo"}], "purpose": "kundmöte"}}
    [found] = score_underlag_candidates(TX, [item("1", extraction("Espresso House", "2026-05-12", 184), answers)])
    assert found["inbox_item_id"] == "1"
    assert found["confidence"] >= CANDIDATE_MIN_CONFIDENCE
    assert found["amountSource"] == "total"
    assert found["channelContext"] == answers

  def test_never_offers_a_purchase_for_money_that_came_in_nor_a_refund_for_money_that_went_out(self) -> None:
    items = [
      item("purchase", extraction("Espresso House", "2026-05-12", 184, documentKind="receipt")),
      item("refund", extraction("Espresso House", "2026-05-12", -184, documentKind="receipt")),
    ]
    assert ids(score_underlag_candidates(TX, items)) == ["purchase"]
    assert ids(score_underlag_candidates({**TX, "amount": 184}, items)) == ["refund"]

  def test_offers_a_nameless_invoice_either_way(self) -> None:
    own_invoice = item("own", extraction(None, "2026-05-12", 184, documentKind="supplier_invoice"))
    assert ids(score_underlag_candidates({**TX, "amount": 184}, [own_invoice])) == ["own"]

  def test_rejects_a_same_amount_receipt_from_a_different_month(self) -> None:
    assert score_underlag_candidates(TX, [item("2", extraction("Okänd", "2026-01-02", 184))]) == []

  def test_does_not_propose_a_receipt_whose_amount_cannot_be_compared(self) -> None:
    euros = item("3", extraction("Espresso House", "2026-05-12", 184, "EUR"))
    assert score_underlag_candidates(TX, [euros]) == []
    # A total resolved into kronor is compared, within the rate spread.
    [found] = score_underlag_candidates({**TX, "amount": -2100}, [{**euros, "sek_total": 2050}])
    assert (found["total_amount"], found["currency"], found["amountAgrees"]) == (184, "EUR", True)

  @pytest.mark.parametrize(
    ("supplier", "total", "agrees"), [("Espresso House", 184, True), ("Okänd", 184, True), ("Okänd", 186, False), ("Okänd", 9000, False)]
  )
  def test_offers_every_receipt_whose_date_does_not_parse_as_accounted_does(self, supplier: str, total: float, agrees: bool) -> None:
    [found] = score_underlag_candidates(TX, [item("unread", extraction(supplier, "12 maj 2026", total))])
    assert math.isnan(found["confidence"])
    assert found["amountAgrees"] is agrees
    assert '"confidence":null' in js_stringify(found)

  def test_a_date_that_does_not_parse_keeps_the_prominent_amounts_out(self) -> None:
    assert score_underlag_candidates(AVGIFT, [item("avtal", extraction("SEB", "26 augusti", prominent=[{"amount": 2500, "label": "Pris"}]))]) == []

  def test_skips_extractions_with_no_usable_signal(self) -> None:
    assert score_underlag_candidates(TX, [item("4", extraction("Espresso House"))]) == []

  def test_returns_the_strongest_candidates_first(self) -> None:
    weak, strong = item("weak", extraction(None, "2026-05-13", 184)), item("strong", extraction("Espresso House", "2026-05-12", 184))
    assert ids(score_underlag_candidates(TX, [weak, strong])) == ["strong", "weak"]
    assert len(score_underlag_candidates(TX, [weak, strong, weak, weak])) == 3

  def test_proposes_a_non_invoice_document_via_its_prominent_amounts(self) -> None:
    agreement = extraction("SEB", "2026-08-26", prominent=[{"amount": 2500, "label": "Anslutnings-/Engångspris"}])
    [found] = score_underlag_candidates(AVGIFT, [item("avtal", agreement)])
    assert found["inbox_item_id"] == "avtal"
    assert CANDIDATE_MIN_CONFIDENCE <= found["confidence"] < 1
    assert found["amountSource"] == "prominent"
    assert found["total_amount"] is None
    # Grouped with a non-breaking space, as toLocaleString('sv-SE') does.
    assert "Exakt belopp i dokumentet: 2\u00a0500 SEK (Anslutnings-/Engångspris)" in found["matchReasons"]

  def test_scores_a_promoted_total_as_fallback_grade(self) -> None:
    promoted = extraction("SEB", "2026-08-26", 2500, prominent=[{"amount": 2500, "label": "Anslutnings-/Engångspris"}], totalSource="prominent")
    [found] = score_underlag_candidates(AVGIFT, [item("promoted", promoted)])
    assert found["confidence"] < 1
    assert found["amountSource"] == "prominent"

  def test_scores_a_user_corrected_total_at_full_weight(self) -> None:
    corrected = extraction("SEB", "2026-08-26", 2500, prominent=[{"amount": 9999, "label": "Fel belopp"}], totalSource=None)
    [found] = score_underlag_candidates(AVGIFT, [item("corrected", corrected)])
    assert (found["confidence"], found["amountSource"], found["total_amount"]) == (1, "total", 2500)

  def test_does_not_let_a_prominent_amount_alone_carry_a_dateless_document_over_the_floor(self) -> None:
    dateless = extraction("SEB", prominent=[{"amount": 25000, "label": "Insatt belopp"}])
    assert score_underlag_candidates({**TX, "amount": -25000}, [item("intyg", dateless)]) == []

  def test_does_not_match_an_avtal_to_a_later_charge_on_amount_and_merchant_alone(self) -> None:
    charge = {**TX, "description": "TELIA SVERIGE AB", "merchant_name": "Telia Sverige AB", "amount": -349}
    avtal = extraction("Telia Sverige AB", "2026-01-15", prominent=[{"amount": 349, "label": "Månadspris"}])
    assert score_underlag_candidates(charge, [item("telia", avtal)]) == []

  def test_rejects_a_non_invoice_document_whose_prominent_amounts_all_disagree(self) -> None:
    wrong = extraction("Espresso House", "2026-05-12", prominent=[{"amount": 9999, "label": "Pris"}])
    assert score_underlag_candidates(TX, [item("wrong", wrong)]) == []

  @pytest.mark.parametrize("missing", ["date", "amount"])
  def test_returns_nothing_for_a_transaction_with_no_date_or_amount(self, missing: str) -> None:
    assert score_underlag_candidates({**TX, missing: None}, [item("5", extraction("Espresso House", "2026-05-12", 184))]) == []


class TestTheRowsOwnSumAgainstANearOne:
  """crm#1962: one seller's monthly charge moves by a few kronor, so the other month's document is near the row's sum and can sit
  nearer the row's date."""

  FEE = {**TX, "id": "tx-fee", "date": "2026-10-19", "description": "EXEMPELBANKEN AVGIFT", "merchant_name": "Exempelbanken", "amount": -182}

  @staticmethod
  def invoice(item_id: str, date: str, total: float) -> dict[str, Any]:
    return item(item_id, extraction("Exempelbanken AB", date, total))

  @pytest.mark.parametrize(("exact_date", "near_date"), [("2026-10-12", "2026-10-19"), ("2026-10-19", "2026-10-12")])
  def test_offers_only_the_exact_sum(self, exact_date: str, near_date: str) -> None:
    exact, near = self.invoice("exact", exact_date, 182), self.invoice("near", near_date, 185)
    for items in ([exact, near], [near, exact]):
      [found] = score_underlag_candidates(self.FEE, items)
      assert (found["inbox_item_id"], found["amountAgrees"]) == ("exact", True)

  def test_still_scores_the_near_sum_above_the_exact_one_on_name_and_date(self) -> None:
    [near] = score_underlag_candidates(self.FEE, [self.invoice("near", "2026-10-19", 185)])
    [exact] = score_underlag_candidates(self.FEE, [self.invoice("exact", "2026-10-12", 182)])
    assert near["confidence"] > exact["confidence"]

  def test_keeps_a_near_sum_as_a_candidate_when_no_document_has_the_rows_sum(self) -> None:
    [found] = score_underlag_candidates(self.FEE, [self.invoice("near", "2026-10-19", 185)])
    assert (found["inbox_item_id"], found["amountAgrees"]) == ("near", False)
