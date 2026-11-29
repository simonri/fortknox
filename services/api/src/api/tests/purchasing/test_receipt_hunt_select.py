"""Port of src/lib/receipt-hunt/__tests__/select.test.ts (37): the hunt's judgement, which pairing gets proposed and
every reason one does not. Pure, so no database is involved. agent's scoreUnderlagCandidates runs as its TS behavior
(purchasing_fakes) while it is a stub, so the scoring seams these cases pin are the real ones.
"""

from typing import Any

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


class TestCanHaveEmailReceipt:
  """Which purchases are worth a mailbox search: salary and tax rows, being the largest, consumed the search budget."""

  def test_skips_salary_which_no_merchant_confirms_by_mail(self) -> None:
    assert can_have_email_receipt("Lön Juli Jakob Överföring via internet") is False

  def test_skips_tax_even_when_the_bank_has_truncated_the_word(self) -> None:
    assert can_have_email_receipt("Inbetalning skat BG 0000050501055 Bg-bet. via internet") is False
    assert can_have_email_receipt("Skatt lön Juni   BG 0000050501055 Bg-bet. via internet") is False

  def test_keeps_a_supplier_invoice_paid_over_bankgiro(self) -> None:
    assert can_have_email_receipt("Kontorsplatser j BG 0000059142596 Bg-bet. via internet") is True

  def test_keeps_an_expense_reimbursement_which_has_a_receipt_behind_it(self) -> None:
    assert can_have_email_receipt("Utlägg Norwegian Överföring via internet") is True

  def test_keeps_ordinary_card_purchases(self) -> None:
    assert can_have_email_receipt("ANTHROPIC* CLAUDE SUB SAN FRANCISCO Kortköp/uttag") is True
    assert can_have_email_receipt("Elgiganten Aktiebolag K3667 Kortköp/uttag") is True

  def test_hunts_a_transaction_with_no_description_rather_than_silently_dropping_it(self) -> None:
    assert can_have_email_receipt(None) is True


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
    landlord = tx(description="Kontorsplatser j BG 0000059142596 Bg-bet. via internet", merchant_name=None, amount=-15000, date="2026-07-04")
    invoice = {"vendor": "Stockholm Innovation & Growth AB", "date": "2026-07-02", "amount": None, "currency": None}
    assert worth_fetching(invoice, [landlord]) is False
    assert worth_fetching(invoice, [landlord], [landlord]) is True

  def test_still_refuses_when_the_dates_are_nowhere_near_each_other(self) -> None:
    landlord = tx(description="Kontorsplatser j BG", merchant_name=None, amount=-15000, date="2026-07-04")
    stale = {"vendor": "Stockholm Innovation & Growth AB", "date": "2025-11-02", "amount": None, "currency": None}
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
