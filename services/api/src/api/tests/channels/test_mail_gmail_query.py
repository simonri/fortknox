"""Port of src/extensions/general/mail/lib/__tests__/gmail-query.test.ts. Cases are drawn from the real bank descriptors and
confirmed receipt pairs observed in production."""

import re
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

import pytest
from api.auth.google_oauth import GoogleOAuthClient
from api.mail.gmail_query import DAYS_AFTER, DAYS_BEFORE, amount_terms, build_gmail_query, looks_like_receipt, merchant_terms
from api.mail.google_oauth import build_authorization_url
from api.mail.types import MailSearchQuery

BASE: MailSearchQuery = {"merchant": "circle", "amount": 438.75, "currency": "SEK", "date": "2026-05-02"}


class TestMerchantTerms:
  def test_drops_legal_forms_and_other_tokens_that_would_match_the_whole_mailbox(self) -> None:
    assert merchant_terms("circle k") == ["circle"]
    assert merchant_terms("ryde sweden") == ["ryde"]
    assert merchant_terms("") == []
    assert merchant_terms(None) == []

  def test_keeps_at_most_three_terms_so_the_query_stays_selective(self) -> None:
    assert merchant_terms("alviks kott och fisk stockholm sodermalm") == ["alviks", "kott", "fisk"]


class TestAmountTerms:
  def test_offers_both_swedish_and_international_decimal_forms(self) -> None:
    assert amount_terms(438.75) == ["438.75", "438,75"]

  def test_adds_the_bare_integer_when_the_amount_is_whole(self) -> None:
    assert amount_terms(425) == ["425.00", "425,00", "425"]

  def test_ignores_the_sign_since_bank_outflows_are_negative(self) -> None:
    assert amount_terms(-425) == amount_terms(425)

  @pytest.mark.parametrize("amount", [15000, 15000.0, Decimal("15000.00")])
  def test_groups_thousands_with_a_space_as_swedish_invoices_do(self, amount: float | Decimal) -> None:
    assert amount_terms(amount) == ["15000.00", "15000,00", "15000", "15 000,00", "15 000"]


class TestBuildGmailQuery:
  def test_brackets_the_purchase_with_an_asymmetric_window(self) -> None:
    query = build_gmail_query(BASE)
    # Receipts arrive at or after the purchase; the bank may post it late.
    assert DAYS_AFTER > DAYS_BEFORE
    assert "after:2026/04/28" in query
    assert "before:2026/05/13" in query

  def test_leads_with_the_amount_then_ors_the_merchant(self) -> None:
    assert re.search(r'\("438\.75" OR .*"circle"', build_gmail_query(BASE))

  def test_still_searches_on_amount_alone_when_the_merchant_is_unusable(self) -> None:
    query = build_gmail_query({**BASE, "merchant": "ab"})
    assert '"438.75"' in query
    assert '"ab"' not in query

  def test_does_not_require_an_attachment_because_many_receipts_are_the_body(self) -> None:
    assert "has:attachment" not in build_gmail_query(BASE)

  def test_the_hunts_query_searches_the_whole_mailbox_for_the_aliases(self) -> None:
    query = build_gmail_query({**BASE, "useDateWindow": False, "requireAttachment": True, "aliases": [" Anthropic ", "x"]})
    assert query == '("438.75" OR "438,75" OR "Anthropic") has:attachment -in:chats'


class TestLooksLikeReceipt:
  def test_keeps_plausible_receipts(self) -> None:
    assert looks_like_receipt("Ditt kvitto från Circle K", "no-reply@circlek.se") is True
    assert looks_like_receipt("Your receipt from Anthropic", "billing@anthropic.com") is True

  def test_drops_the_obvious_non_receipts_before_anything_expensive_reads_them(self) -> None:
    assert looks_like_receipt("Nyhetsbrev maj", "news@example.com") is False
    assert looks_like_receipt("Calendar invite: standup", "cal@example.com") is False


def test_the_authorization_url_carries_the_csrf_state_and_only_the_reading_scope() -> None:
  url = build_authorization_url(GoogleOAuthClient("cid", "sec", "https://app.fortknox.example/cb"), "signed-state")
  params = parse_qs(urlsplit(url).query)
  assert params["state"] == ["signed-state"]
  # Read-only, and offline so a refresh token is actually issued.
  assert params["scope"] == ["https://www.googleapis.com/auth/gmail.readonly"]
  assert params["access_type"] == ["offline"]
  # include_granted_scopes would let Google fold scopes this app was granted elsewhere into the token.
  assert "include_granted_scopes" not in params


class TestMerchantTermsFromARealBankDescription:
  def test_does_not_search_for_the_month_in_a_salary_row(self) -> None:
    assert "Juli" not in merchant_terms("Lön Juli Anna Överföring via internet")

  def test_drops_the_payment_rail_and_keeps_what_names_the_supplier(self) -> None:
    terms = [t.lower() for t in merchant_terms("Kontor Hubben apr BG 0000001234567 Bg-bet. via internet")]
    assert not {"apr", "via", "internet"} & set(terms)

  def test_still_keeps_what_actually_names_the_supplier(self) -> None:
    assert "hubben" in [t.lower() for t in merchant_terms("Kontor Hubben apr BG 0000001234567 Bg-bet. via internet")]

  def test_leaves_an_ordinary_card_purchase_alone(self) -> None:
    assert "Elgiganten" in merchant_terms("Elgiganten Aktiebolag")
