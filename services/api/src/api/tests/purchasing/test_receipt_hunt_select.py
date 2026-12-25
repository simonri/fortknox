"""Port of src/lib/receipt-hunt/__tests__/select.test.ts (44): the hunt's judgement, which pairing gets proposed and
every reason one does not. Pure, so no database is involved. agent's scoreUnderlagCandidates runs as its TS behavior
(purchasing_fakes) while it is a stub, so the scoring seams these cases pin are the real ones.
"""

from typing import Any

import pytest
from api.expenses.receipt_hunt.select import (
  AMBIGUITY_MARGIN,
  HUNT_MIN_CONFIDENCE,
  HuntPoolItem,
  HuntTransaction,
  SuppressionSets,
  can_have_email_receipt,
  pair_key,
  receipt_identity,
  select_proposals,
  worth_fetching,
)


def tx(**overrides: Any) -> HuntTransaction:
  return {  # type: ignore[return-value]
    "id": "tx-1",
    "company_id": "co-1",
    "date": "2026-05-02",
    "description": "CIRCLE K 421",
    "merchant_name": "Circle K",
    "amount": -438.75,
    "currency": "SEK",
    "amount_sek": -438.75,
    "exchange_rate": None,
    **overrides,
  }


def item(overrides: dict[str, Any] | None = None, extraction: dict[str, Any] | None = None) -> HuntPoolItem:
  return {  # type: ignore[return-value]
    "id": "item-1",
    "document_id": "doc-1",
    "extracted_data": {
      "supplier": {"name": "Circle K"},
      "invoice": {"invoiceDate": "2026-05-02", "currency": "SEK"},
      "totals": {"total": 438.75, "vatAmount": 87.75},
      **(extraction or {}),
    },
    "channel_context": None,
    **(overrides or {}),
  }


def suppression(*, tx_ids: set[str] | None = None, doc_ids: set[str] | None = None, rejected: set[str] | None = None) -> SuppressionSets:
  return {"claimedTransactionIds": tx_ids or set(), "claimedDocumentIds": doc_ids or set(), "rejectedPairs": rejected or set()}


NO_SUPPRESSION = suppression()


class TestSelectProposals:
  def test_proposes_an_exact_same_day_match(self) -> None:
    result = select_proposals([tx()], [item()], NO_SUPPRESSION)
    assert len(result) == 1
    assert (result[0]["transaction_id"], result[0]["document_id"], result[0]["inbox_item_id"]) == ("tx-1", "doc-1", "item-1")
    assert result[0]["confidence"] >= HUNT_MIN_CONFIDENCE

  def test_never_proposes_a_refund_receipt_for_the_purchase_it_refunds(self) -> None:
    # The return receipt carries the purchase's amount below zero: money back, never this outflow (crm#1779).
    refund = item({"id": "item-refund", "document_id": "doc-refund"}, {"documentKind": "receipt", "totals": {"total": -438.75, "vatAmount": -87.75}})
    assert select_proposals([tx()], [refund], NO_SUPPRESSION) == []
    purchase = item({}, {"documentKind": "receipt"})
    assert [p["document_id"] for p in select_proposals([tx()], [refund, purchase], NO_SUPPRESSION)] == ["doc-1"]

  def test_returns_nothing_when_the_pool_is_empty(self) -> None:
    assert select_proposals([tx()], [], NO_SUPPRESSION) == []

  def test_never_proposes_on_the_prominent_amounts_fallback(self) -> None:
    # A bankintyg whose printed "Insatt belopp" equals a same-day outflow scores 0.85 on the shared matcher; the hunt
    # scans outflows only, so fallback-scored candidates are for the picker and the agent, never the nightly hunt.
    bankintyg = item(
      {"id": "item-intyg", "document_id": "doc-intyg"},
      {
        "supplier": {"name": None},
        "totals": {"total": None, "vatAmount": None},
        "documentKind": "other",
        "prominentAmounts": [{"amount": 438.75, "label": "Insatt belopp"}],
      },
    )
    assert select_proposals([tx()], [bankintyg], NO_SUPPRESSION) == []

  def test_never_proposes_on_a_promoted_total_either(self) -> None:
    # The totalSource 'prominent' stamp demotes a promoted total back to fallback grade in the shared scorer.
    promoted = item(
      {"id": "item-promoted", "document_id": "doc-promoted"},
      {
        "supplier": {"name": None},
        "totals": {"total": 438.75, "vatAmount": None},
        "totalSource": "prominent",
        "documentKind": "other",
        "prominentAmounts": [{"amount": 438.75, "label": "Insatt belopp"}],
      },
    )
    assert select_proposals([tx()], [promoted], NO_SUPPRESSION) == []

  def test_skips_a_transaction_that_already_has_a_live_proposal(self) -> None:
    assert select_proposals([tx()], [item()], suppression(tx_ids={"tx-1"})) == []

  def test_never_re_proposes_a_pair_a_human_rejected(self) -> None:
    assert select_proposals([tx()], [item()], suppression(rejected={pair_key("tx-1", "doc-1")})) == []

  def test_lets_a_rejection_retire_one_receipt_without_retiring_the_purchase(self) -> None:
    other = item({"id": "item-2", "document_id": "doc-2"})
    result = select_proposals([tx()], [item(), other], suppression(rejected={pair_key("tx-1", "doc-1")}))
    assert len(result) == 1
    assert result[0]["document_id"] == "doc-2"

  def test_drops_a_match_that_clears_the_shared_floor_but_not_the_hunt_floor(self) -> None:
    # Right merchant, right day, wrong amount (>5% out) scores exactly 0.60: good enough for the picker, not to
    # propose unattended.
    wrong_amount = item(
      {},
      {
        "supplier": {"name": "Circle K"},
        "invoice": {"invoiceDate": "2026-05-02", "currency": "SEK"},
        "totals": {"total": 500, "vatAmount": 0},
      },
    )
    assert select_proposals([tx()], [wrong_amount], NO_SUPPRESSION) == []

  def test_drops_a_match_that_fails_even_the_shared_floor(self) -> None:
    weak = item(
      {},
      {
        "supplier": {"name": "Helt Annat Bolag AB"},
        "invoice": {"invoiceDate": "2026-01-02", "currency": "SEK"},
        "totals": {"total": 12_000, "vatAmount": 0},
      },
    )
    assert select_proposals([tx()], [weak], NO_SUPPRESSION) == []

  def test_refuses_to_guess_between_two_equally_good_receipts(self) -> None:
    twin = item({"id": "item-2", "document_id": "doc-2"})
    assert select_proposals([tx()], [item(), twin], NO_SUPPRESSION) == []

  def test_proposes_the_winner_when_it_is_clear_of_the_runner_up(self) -> None:
    weaker = item(
      {"id": "item-2", "document_id": "doc-2"},
      {
        "supplier": {"name": "Circle K"},
        "invoice": {"invoiceDate": "2026-05-05", "currency": "SEK"},
        "totals": {"total": 500, "vatAmount": 0},
      },
    )
    result = select_proposals([tx()], [item(), weaker], NO_SUPPRESSION)
    assert len(result) == 1
    assert result[0]["document_id"] == "doc-1"

  def test_never_spends_one_receipt_on_two_purchases(self) -> None:
    first = tx(id="tx-1", amount=-438.75)
    second = tx(id="tx-2", amount=-438.75, date="2026-05-02")
    assert len(select_proposals([first, second], [item()], NO_SUPPRESSION)) == 1

  def test_caps_a_run_and_takes_the_largest_amounts_first(self) -> None:
    transactions = [
      tx(id="small", amount=-100, description="A", merchant_name="A"),
      tx(id="large", amount=-9000, description="B", merchant_name="B"),
    ]
    pool = [
      item(
        {"id": "i-small", "document_id": "d-small"},
        {"supplier": {"name": "A"}, "invoice": {"invoiceDate": "2026-05-02", "currency": "SEK"}, "totals": {"total": 100, "vatAmount": 0}},
      ),
      item(
        {"id": "i-large", "document_id": "d-large"},
        {"supplier": {"name": "B"}, "invoice": {"invoiceDate": "2026-05-02", "currency": "SEK"}, "totals": {"total": 9000, "vatAmount": 0}},
      ),
    ]
    result = select_proposals(transactions, pool, NO_SUPPRESSION, 1)
    assert len(result) == 1
    assert result[0]["transaction_id"] == "large"

  def test_ignores_an_item_whose_extraction_carries_no_date_and_no_total(self) -> None:
    blank = item({}, {"invoice": {"invoiceDate": None, "currency": "SEK"}, "totals": {"total": None, "vatAmount": None}})
    assert select_proposals([tx()], [blank], NO_SUPPRESSION) == []

  def test_does_not_match_across_currencies_on_amount_alone(self) -> None:
    # 438.75 EUR is not 438.75 SEK: without a comparable amount the pair must not ride on merchant + date.
    euro = item(
      {},
      {
        "supplier": {"name": "Circle K"},
        "invoice": {"invoiceDate": "2026-05-02", "currency": "EUR"},
        "totals": {"total": 438.75, "vatAmount": 0},
      },
    )
    assert select_proposals([tx()], [euro], NO_SUPPRESSION) == []

  def test_exposes_the_margin_and_floor_it_enforces(self) -> None:
    assert HUNT_MIN_CONFIDENCE > 0.6
    assert AMBIGUITY_MARGIN > 0


class TestASumNearThePurchasesAgainstItsOwn:
  """crm#1962: the same seller's other charge, a few kronor off and dated nearer the purchase, outscored the document
  with the purchase's own sum."""

  FEE = tx(id="tx-fee", date="2026-10-19", description="EXEMPELBANKEN AVGIFT", merchant_name="Exempelbanken", amount=-182, amount_sek=-182)

  @staticmethod
  def invoice(item_id: str, date: str, total: float) -> HuntPoolItem:
    return item(
      {"id": item_id, "document_id": f"doc-{item_id}"},
      {"supplier": {"name": "Exempelbanken AB"}, "invoice": {"invoiceDate": date, "currency": "SEK"}, "totals": {"total": total, "vatAmount": 0}},
    )

  @pytest.mark.parametrize(
    ("exact_date", "near_date"),
    [("2026-10-10", "2026-10-19"), ("2026-10-19", "2026-10-10")],
    ids=["the near sum dated nearer the purchase", "the exact sum dated nearer the purchase"],
  )
  def test_proposes_the_exact_sum(self, exact_date: str, near_date: str) -> None:
    exact, near = self.invoice("exact", exact_date, 182), self.invoice("near", near_date, 185)
    for pool in ([exact, near], [near, exact]):
      assert [p["document_id"] for p in select_proposals([self.FEE], pool, NO_SUPPRESSION)] == ["doc-exact"]

  def test_proposes_nothing_on_a_near_sum_alone_however_well_name_and_date_agree(self) -> None:
    assert select_proposals([self.FEE], [self.invoice("near", "2026-10-19", 185)], NO_SUPPRESSION) == []


class TestCanHaveEmailReceipt:
  """Which purchases are worth a mailbox search: salary and tax rows, being the largest, consumed the search budget."""

  def test_skips_salary_which_no_merchant_confirms_by_mail(self) -> None:
    assert can_have_email_receipt("Lön Juli Jakob Överföring via internet") is False

  def test_skips_tax_even_when_the_bank_has_truncated_the_word(self) -> None:
    assert can_have_email_receipt("Inbetalning skat BG 0000050501055 Bg-bet. via internet") is False
    assert can_have_email_receipt("Skatt lön Juni   BG 0000050501055 Bg-bet. via internet") is False

  def test_skips_compounded_salary_and_tax_wording_an_imported_ledger_uses(self) -> None:
    # feedback seq 956543
    assert can_have_email_receipt("Löneutbetalning: 2026.M.01 - anställd: 1") is False
    assert can_have_email_receipt("Lönespecifikation mars") is False
    assert can_have_email_receipt("Prel Vinstskatt") is False
    assert can_have_email_receipt("Preliminärskatt mars") is False
    assert can_have_email_receipt("Prel BG 0000050501055") is False
    assert can_have_email_receipt("Överföring till skattekonto") is False
    assert can_have_email_receipt("F-skatt september") is False

  def test_does_not_mistake_an_english_word_starting_with_lone_for_salary(self) -> None:
    assert can_have_email_receipt("Lonely Planet Kortköp/uttag") is True

  def test_keeps_a_supplier_invoice_paid_over_bankgiro(self) -> None:
    assert can_have_email_receipt("Kontorsplatser j BG 0000001234567 Bg-bet. via internet") is True

  def test_keeps_an_expense_reimbursement_which_has_a_receipt_behind_it(self) -> None:
    assert can_have_email_receipt("Utlägg Norwegian Överföring via internet") is True

  def test_keeps_ordinary_card_purchases(self) -> None:
    assert can_have_email_receipt("ANTHROPIC* CLAUDE SUB SAN FRANCISCO Kortköp/uttag") is True
    assert can_have_email_receipt("Elgiganten Aktiebolag K3667 Kortköp/uttag") is True

  def test_hunts_a_transaction_with_no_description_rather_than_silently_dropping_it(self) -> None:
    assert can_have_email_receipt(None) is True

  def test_reads_a_note_on_the_vat_of_a_purchase_as_a_purchase_not_as_tax(self) -> None:
    # Verifikat descriptions shaped like the trial run's (2026-10-28): the bank row had no merchant name, so the
    # bookkeeper's note was all the classifier read.
    for description in (
      "ANTHROPIC* CLAUDE SUB SAN FRANCISCO · Anthropic Claude Max, prenumeration. Omvänd skattskyldighet.",
      "Flyg SF KLM · KLM flyg Stockholm-USA, tjänsteresa. Utrikes flyg 0% moms. Kvitto saknas i Accounted.",
      "Partners on Booking BV K3667 · Booking.com, logi. Utländsk logi, ingen avdragsgill moms.",
      "OPENAI *CHATGPT SUBSCR K3667 · ChatGPT Pro. 0% debiterad moms: omvänd skattskyldighet.",
      "sj.se K3667 · SJ, tågresa. Persontransport 6% moms.",
      "Hotel at Booking.com K3667 · Hotell, svenskt boende, 12 % moms",
      "VEVOR 2608110 - EU-varor, omvand moms, purchase",
      "Stripe fee. Ej moms",
      "Fortnox, 1 249 kr inkl. moms",
    ):
      assert can_have_email_receipt(description) is True, description

  def test_still_skips_a_payment_of_vat_or_tax_that_also_carries_a_vat_note(self) -> None:
    for description in ("Betalning moms", "Skattekonto: moms", "Moms 2026-09", "Skatteverket, omvänd skattskyldighet"):
      assert can_have_email_receipt(description) is False, description


def charge(**overrides: Any) -> HuntTransaction:
  # Bank rows usually carry no merchant_name; the descriptor is all there is.
  return tx(
    **{
      "description": "Elgiganten Aktiebolag K3667 Kortköp/uttag",
      "merchant_name": None,
      "amount": -21639,
      "currency": "SEK",
      "date": "2026-08-04",
      **overrides,
    }
  )


def doc(**overrides: Any) -> dict[str, Any]:
  return {"vendor": "Elgiganten", "date": "2026-08-03", "amount": None, "currency": None, **overrides}


class TestWorthFetching:
  """The gate before a download, not the match."""

  def test_fetches_on_a_matching_amount_alone_whatever_the_date_says(self) -> None:
    assert worth_fetching(doc(vendor=None, date="2025-01-01", amount=21639, currency="SEK"), [charge()]) is True

  def test_fetches_on_vendor_and_a_nearby_date_when_the_body_states_no_amount(self) -> None:
    assert worth_fetching(doc(), [charge()]) is True

  def test_does_not_fetch_on_a_vendor_whose_date_is_months_away(self) -> None:
    assert worth_fetching(doc(date="2026-02-01"), [charge()]) is False

  def test_fetches_a_matching_vendor_that_gave_no_date_at_all(self) -> None:
    assert worth_fetching(doc(date=None), [charge()]) is True

  def test_never_converts_currency_to_make_an_amount_agree(self) -> None:
    assert (
      worth_fetching(
        {"vendor": None, "date": "2026-06-15", "amount": 180, "currency": "EUR"},
        [charge(description="ANTHROPIC* CLAUDE SUB", amount=-2014.32, date="2026-06-16")],
      )
      is False
    )

  def test_ignores_a_document_that_matches_nothing_the_company_is_missing(self) -> None:
    assert worth_fetching({"vendor": "Spotify", "date": "2026-08-03", "amount": 119, "currency": "SEK"}, [charge()]) is False


class TestWorthFetchingOnTheSearchThatFoundIt:
  def test_fetches_when_the_purchase_that_found_the_mail_is_close_in_time(self) -> None:
    # The bank calls the landlord "Kontorsplatser j BG"; the invoice names another company. The search that produced
    # this mail was that purchase's own.
    landlord = tx(description="Kontorsplatser j BG 0000001234567 Bg-bet. via internet", merchant_name=None, amount=-15000, date="2026-07-04")
    invoice = {"vendor": "Nordisk Kontorshub AB", "date": "2026-07-02", "amount": None, "currency": None}
    assert worth_fetching(invoice, [landlord]) is False
    assert worth_fetching(invoice, [landlord], [landlord]) is True

  def test_still_refuses_when_the_dates_are_nowhere_near_each_other(self) -> None:
    landlord = tx(description="Kontorsplatser j BG", merchant_name=None, amount=-15000, date="2026-07-04")
    stale = {"vendor": "Nordisk Kontorshub AB", "date": "2025-11-02", "amount": None, "currency": None}
    assert worth_fetching(stale, [landlord], [landlord]) is False


class TestAReceiptAlreadyOfferedElsewhere:
  def test_is_not_offered_again_to_a_second_purchase(self) -> None:
    # One H&M receipt was proposed against a -358 purchase, then against a -354 purchase on the next run.
    assert select_proposals([tx()], [item()], suppression(doc_ids={"doc-1"})) == []


class TestReceiptIdentity:
  """What identifies one purchase's paperwork."""

  def test_collapses_the_invoice_and_the_receipt_for_one_purchase(self) -> None:
    d = {"vendor": "Anthropic", "amount": 180, "currency": "EUR", "date": "2026-06-15", "messageId": "m1"}
    assert receipt_identity({**d, "attachmentName": "Invoice-E19DBF63-0021.pdf"}) == receipt_identity({**d, "attachmentName": "Receipt-2066-0204-8388.pdf"})

  def test_keeps_a_subscription_billing_the_same_amount_every_month_apart(self) -> None:
    assert receipt_identity({"vendor": "Anthropic", "amount": 225, "currency": "EUR", "date": "2026-06-15"}) != receipt_identity(
      {"vendor": "Anthropic", "amount": 225, "currency": "EUR", "date": "2026-07-15"}
    )

  def test_reads_equivalent_totals_as_one_amount(self) -> None:
    assert receipt_identity({"vendor": "Uber", "amount": 0.1 + 0.2, "currency": "SEK", "date": "2026-06-01"}) == receipt_identity(
      {"vendor": "Uber", "amount": 0.3, "currency": "SEK", "date": "2026-06-01"}
    )

  def test_ignores_wrapping_the_matcher_already_folds_away(self) -> None:
    assert receipt_identity({"vendor": "Loopia AB", "amount": 388, "currency": "SEK", "date": "2026-06-11"}) == receipt_identity(
      {"vendor": "LOOPIA", "amount": 388, "currency": "SEK", "date": "2026-06-11"}
    )

  def test_keeps_two_suppliers_apart(self) -> None:
    assert receipt_identity({"vendor": "Loopia", "amount": 388, "currency": "SEK", "date": "2026-06-11"}) != receipt_identity(
      {"vendor": "Hetzner", "amount": 388, "currency": "SEK", "date": "2026-06-11"}
    )

  def test_never_lets_a_missing_vendor_make_two_documents_the_same(self) -> None:
    assert receipt_identity({"vendor": None, "amount": 500, "currency": "SEK", "messageId": "m1", "attachmentName": "invoice.pdf"}) != receipt_identity(
      {"vendor": "", "amount": 500, "currency": "SEK", "messageId": "m2", "attachmentName": "invoice.pdf"}
    )
