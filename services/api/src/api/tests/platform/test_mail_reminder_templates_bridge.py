"""The reminder email bridge: src/lib/email/__tests__/reminder-templates.test.ts and the reminder class of
brand-mail-snapshots.test.ts at the previous pin (b0b481b9d), the cases the f55bc8614 pin removed with the reminder
email templates. They cover the bridge api.mailer.reminder_templates keeps for the reminder processor and go with it
(invoicing.delta.17, FOLLOWUPS platform.delta.04). The pin's cases are in test_mail_reminder_templates.py.

The renders and reminderPrincipal go through invoicing's helpers (getAmountToPay, companyWithInvoicePaymentAccount,
customerGreetingName, buildInvoicePaymentRows), ported early by invoicing.api.01. The case whose OCR reference row
needs purchasing's luhn.ts generateOcrReference carries needs_stub until purchasing lands.
"""

import dataclasses
import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from api.common.format import format_currency
from api.mailer.brand_sender import get_base_url_for_brand, get_sender_for_company
from api.mailer.reminder_templates import (
  ReminderEmailData,
  calculate_reminder_amounts,
  format_reminder_total_due,
  generate_reminder_email_html,
  generate_reminder_email_subject,
  generate_reminder_email_text,
  reminder_principal,
)
from api.tests.fixtures.accounted_rows import make_company_settings, make_customer, make_invoice
from api.tests.platform.mail_fakes import BrandResolver, make_brand

company = make_company_settings(company_name="Acme AB")
customer = make_customer(name="Erik Andersson", customer_type="individual", email="erik@example.se")
invoice = make_invoice(invoice_number="F2026010", invoice_date="2026-04-15", due_date="2026-05-01", currency="SEK", total=10_000)
eur_invoice = make_invoice(invoice_number="F2026011", invoice_date="2026-04-15", due_date="2026-05-01", currency="EUR", total=1_000)

BASE: dict[str, Any] = {
  "invoice": invoice,
  "customer": customer,
  "company": company,
  "reminder_level": 1,
  "days_overdue": 25,
  "action_url": "https://example.com/invoice-action/abc",
}
EUR_BASE: dict[str, Any] = {**BASE, "invoice": eur_invoice}
SURCHARGES: dict[str, Any] = {"interest_amount": 86.3, "interest_rate": 0.105, "interest_from_date": "2026-05-01", "interest_days": 30, "reminder_fee": 60}
NO_SURCHARGES: dict[str, Any] = {"interest_amount": 0, "interest_rate": 0, "interest_from_date": "2026-05-01", "interest_days": 0, "reminder_fee": 0}


def reminder(**kw: Any) -> ReminderEmailData:
  return ReminderEmailData(**kw)


class TestSurcharges:
  def test_renders_drojsmalsranta_and_paminnelseavgift_in_html_when_set(self) -> None:
    html = generate_reminder_email_html(reminder(**BASE, **SURCHARGES))
    assert "Ursprungligt belopp:" in html
    assert "Dröjsmålsränta" in html
    assert "Påminnelseavgift:" in html
    assert "Att betala:" in html
    assert "10,5%" in html  # rate display (sv-SE format)
    assert "30 dagar" in html

  def test_omits_surcharge_rows_when_both_are_zero(self) -> None:
    html = generate_reminder_email_html(reminder(**BASE, **{**NO_SURCHARGES, "interest_rate": 0.105}))
    assert "Dröjsmålsränta" not in html
    assert "Påminnelseavgift:" not in html
    assert "Att betala:" in html

  def test_renders_surcharges_in_plain_text(self) -> None:
    text = generate_reminder_email_text(reminder(**BASE, **SURCHARGES))
    assert "Ursprungligt belopp" in text
    assert "Dröjsmålsränta" in text
    assert "Påminnelseavgift" in text
    assert "Att betala" in text

  def test_subject_includes_surcharge_note_when_surcharges_apply(self) -> None:
    subject = generate_reminder_email_subject(reminder(**BASE, **SURCHARGES))
    assert "F2026010" in subject
    assert "inkl. dröjsmålsränta" in subject

  def test_subject_is_unchanged_when_no_surcharges_apply(self) -> None:
    subject = generate_reminder_email_subject(reminder(**BASE, **NO_SURCHARGES))
    assert "inkl. dröjsmålsränta" not in subject
    assert "F2026010" in subject


class TestCalculateReminderAmounts:
  def test_renders_a_split_total_as_two_amounts_never_one_mixed_scalar(self) -> None:
    amounts = calculate_reminder_amounts(invoice_total=1_000, interest_amount=10, reminder_fee=60, currency="EUR")
    assert format_reminder_total_due(amounts) == f"{format_currency(1_010, 'EUR')} + {format_currency(60, 'SEK')}"


EUR_SURCHARGES: dict[str, Any] = {"interest_amount": 10, "interest_rate": 0.105, "interest_from_date": "2026-05-01", "interest_days": 30, "reminder_fee": 60}


class TestStatutoryFeeCurrency:
  """Lag 1981:739: the påminnelseavgift is a SEK statute."""

  def test_never_labels_the_60_kr_fee_with_the_invoice_currency_in_html(self) -> None:
    html = generate_reminder_email_html(reminder(**EUR_BASE, **EUR_SURCHARGES))
    # The påminnelseavgift is capped at 60 kr by Lag 1981:739; rendering it as 60 EUR demands roughly 690 kr.
    assert format_currency(60, "EUR") not in html
    assert format_currency(60, "SEK") in html

  def test_never_sums_a_sek_fee_into_a_eur_total_in_html(self) -> None:
    html = generate_reminder_email_html(reminder(**EUR_BASE, **EUR_SURCHARGES))
    # 1000 EUR invoice + 10 EUR interest = 1010 EUR, plus 60 kr alongside.
    assert format_currency(1_010, "EUR") in html
    assert format_currency(1_070, "EUR") not in html
    assert "Lag 1981:739" in html

  def test_never_labels_the_fee_with_the_invoice_currency_in_plain_text(self) -> None:
    text = generate_reminder_email_text(reminder(**EUR_BASE, **EUR_SURCHARGES))
    assert f"Påminnelseavgift: {format_currency(60, 'SEK')}" in text
    assert format_currency(60, "EUR") not in text
    assert f"Att betala: {format_currency(1_010, 'EUR')} + {format_currency(60, 'SEK')}" in text

  def test_never_quotes_a_mixed_currency_amount_in_the_subject(self) -> None:
    subject = generate_reminder_email_subject(reminder(**EUR_BASE, **EUR_SURCHARGES))
    assert format_currency(1_070, "EUR") not in subject
    assert f"{format_currency(1_010, 'EUR')} + {format_currency(60, 'SEK')}" in subject

  def test_leaves_a_sek_invoice_untouched_one_currency_one_total_no_split_note(self) -> None:
    data = reminder(**BASE, **SURCHARGES)
    html = generate_reminder_email_html(data)
    text = generate_reminder_email_text(data)
    subject = generate_reminder_email_subject(data)
    assert format_currency(60, "SEK") in html
    assert format_currency(10_146.3, "SEK") in html
    assert "Lag 1981:739" not in html
    assert f"Påminnelseavgift: {format_currency(60, 'SEK')}" in text
    assert f"Att betala: {format_currency(10_146.3, 'SEK')}" in text
    assert " + " not in text
    assert format_currency(10_146.3, "SEK") in subject

  def test_does_not_append_a_sek_note_when_the_fee_is_disabled_on_a_eur_invoice(self) -> None:
    html = generate_reminder_email_html(reminder(**EUR_BASE, **{**EUR_SURCHARGES, "reminder_fee": 0}))
    assert "Lag 1981:739" not in html
    assert format_currency(1_010, "EUR") in html


# 12 500 total with a 3 750 ROT deduction: the customer was asked for 8 750; the 3 750 is a claim on Skatteverket
# and must never be dunned.
rot_invoice = make_invoice(invoice_number="F2026012", invoice_date="2026-04-15", due_date="2026-05-01", currency="SEK", total=12_500, deduction_total=3_750)
ROT_DATA: dict[str, Any] = {
  **BASE,
  "invoice": rot_invoice,
  "interest_amount": 0,
  "interest_rate": 0,
  "interest_from_date": "2026-05-02",
  "interest_days": 0,
  "reminder_fee": 0,
}


class TestRotRutAvdragFakturamodellen:
  def test_reminder_principal_is_the_customer_share(self) -> None:
    assert reminder_principal(rot_invoice, company) == 8_750
    assert reminder_principal(invoice, company) == 10_000

  def test_html_text_and_subject_never_quote_the_pre_deduction_total(self) -> None:
    html = generate_reminder_email_html(reminder(**ROT_DATA))
    text = generate_reminder_email_text(reminder(**ROT_DATA))
    subject = generate_reminder_email_subject(reminder(**{**ROT_DATA, "reminder_fee": 60}))
    for out in (html, text):
      assert format_currency(8_750, "SEK") in out
      assert format_currency(12_500, "SEK") not in out
    assert format_currency(12_500, "SEK") not in subject

  def test_folds_interest_and_fee_onto_the_customer_share(self) -> None:
    amounts = calculate_reminder_amounts(invoice_total=reminder_principal(rot_invoice, company), interest_amount=12.5, reminder_fee=60, currency="SEK")
    assert amounts.total_due == Decimal("8822.5")


multi_currency_company = make_company_settings(
  company_name="Acme AB",
  bank_name="Svenska Banken",
  iban="SE4550000000058398257466",
  bic="ESSESESS",
  invoice_payment_accounts={
    "SEK": {"bank_name": "Svenska Banken", "iban": "SE4550000000058398257466", "bic": "ESSESESS"},
    "EUR": {"bank_name": "Deutsche Bank", "iban": "DE89370400440532013000", "bic": "DEUTDEFF"},
  },
)


class TestPaymentDetailsFollowTheInvoiceCurrency:
  def test_prints_the_eur_account_on_a_eur_reminder_never_the_sek_iban(self) -> None:
    data = reminder(**{**BASE, **NO_SURCHARGES, "company": multi_currency_company, "invoice": eur_invoice})
    for out in (generate_reminder_email_html(data), generate_reminder_email_text(data)):
      assert "DE89 3704 0044 0532 0130 00" in out
      assert "DEUTDEFF" in out
      assert "SE45 5000 0000 0583 9825 7466" not in out
      assert "ESSESESS" not in out

  def test_keeps_the_sek_account_on_a_sek_reminder(self) -> None:
    data = reminder(**{**BASE, **NO_SURCHARGES, "company": multi_currency_company, "invoice": invoice})
    for out in (generate_reminder_email_html(data), generate_reminder_email_text(data)):
      assert "SE45 5000 0000 0583 9825 7466" in out
      assert "DE89 3704 0044 0532 0130 00" not in out

  def test_never_falls_back_to_the_legacy_sek_fields_for_a_eur_reminder_when_no_eur_account_exists(self) -> None:
    sek_only = make_company_settings(company_name="Acme AB", bank_name="Svenska Banken", iban="SE4550000000058398257466", bic="ESSESESS")
    data = reminder(**{**BASE, **NO_SURCHARGES, "company": sek_only, "invoice": eur_invoice})
    for out in (generate_reminder_email_html(data), generate_reminder_email_text(data)):
      assert "SE45 5000 0000 0583 9825 7466" not in out
      assert "Svenska Banken" not in out


ZERO_SURCHARGES: dict[str, Any] = {"interest_amount": 0, "interest_rate": 0, "interest_from_date": "2026-05-02", "interest_days": 0, "reminder_fee": 0}


def with_overrides(overrides: Any) -> ReminderEmailData:
  return reminder(**{**BASE, **ZERO_SURCHARGES, "company": make_company_settings(company_name="Acme AB", reminder_text_overrides=overrides)})


class TestPerCompanyOverrides:
  def test_renders_the_stock_texts_when_no_overrides_are_stored(self) -> None:
    data = with_overrides(None)
    assert "Vi vill påminna dig om att faktura F2026010 förföll till betalning den 2026-05-01." in generate_reminder_email_text(data)
    assert "Om du redan har betalat kan du bortse från denna påminnelse." in generate_reminder_email_html(data)
    assert generate_reminder_email_subject(data) == f"Vänlig påminnelse: Faktura F2026010 - {format_currency(10_000, 'SEK')}"

  def test_the_stock_final_level_is_an_inkassovarning_never_fee_math(self) -> None:
    data = dataclasses.replace(with_overrides(None), reminder_level=3)
    text = generate_reminder_email_text(data)
    html = generate_reminder_email_html(data)
    for out in (text, html):
      assert "inkassovarning" in out
      assert "överlämnas fordran till inkasso" in out
      assert "lag (1981:739)" in out
      assert "inom 8 dagar" in out
      # Text only: no fee amount is promised or invented by the template.
      assert "450" not in out
    # The opening inkassovarning paragraph keeps the red emphasis.
    assert "color: #dc2626; font-weight: 500;" in html

  def test_a_body_override_wins_in_html_and_text_the_subject_stays_stock(self) -> None:
    data = with_overrides({"level_1": {"body": "Vår helt egna påminnelsetext."}})
    for out in (generate_reminder_email_text(data), generate_reminder_email_html(data)):
      assert "Vår helt egna påminnelsetext." in out
      assert "Vi vill påminna dig om att faktura" not in out
    assert "Vänlig påminnelse: Faktura F2026010" in generate_reminder_email_subject(data)

  def test_a_subject_override_wins_and_owns_the_whole_line_no_automatic_suffix(self) -> None:
    data = dataclasses.replace(
      with_overrides({"level_1": {"subject": "Obetald faktura {fakturanummer}"}}), interest_amount=86.3, interest_rate=0.105, interest_days=30, reminder_fee=60
    )
    subject = generate_reminder_email_subject(data)
    assert subject == "Obetald faktura F2026010"
    assert "inkl. dröjsmålsränta" not in subject
    # The body is untouched by a subject-only override.
    assert "Vi vill påminna dig om att faktura" in generate_reminder_email_text(data)

  def test_substitutes_the_documented_placeholders_in_overrides(self) -> None:
    data = with_overrides(
      {
        "level_1": {
          "body": "Faktura {fakturanummer} till {kundnamn} ({förnamn}) från {företag} förföll {förfallodatum} ({dagar} dagar sedan). Att betala: {belopp}. Skickad {fakturadatum}."  # noqa: E501
        }
      }
    )
    expected = f"Faktura F2026010 till Erik Andersson (Erik) från Acme AB förföll 2026-05-01 (25 dagar sedan). Att betala: {format_currency(10_000, 'SEK')}. Skickad 2026-04-15."  # noqa: E501
    assert expected in generate_reminder_email_text(data)

  def test_leaves_unknown_placeholders_as_literal_text(self) -> None:
    assert "Hej {okänd} värld" in generate_reminder_email_text(with_overrides({"level_1": {"body": "Hej {okänd} värld"}}))

  def test_falls_back_to_the_default_for_whitespace_only_override_fields(self) -> None:
    data = with_overrides({"level_1": {"subject": "   ", "body": "\n"}})
    assert "Vänlig påminnelse: Faktura F2026010" in generate_reminder_email_subject(data)
    assert "Vi vill påminna dig om att faktura" in generate_reminder_email_text(data)

  def test_escapes_override_content_in_html_and_keeps_paragraph_breaks(self) -> None:
    data = with_overrides({"level_1": {"body": "Första stycket <script>alert(1)</script>\n\nAndra stycket\nmed radbrytning"}})
    html = generate_reminder_email_html(data)
    assert "<script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "Andra stycket<br>med radbrytning" in html
    # Two paragraphs -> two <p> blocks.
    assert len(re.findall("Första stycket", html)) == 1
    assert '<p style="margin: 0 0 15px 0;">Andra stycket<br>med radbrytning</p>' in html

  def test_applies_an_override_only_to_its_own_level(self) -> None:
    overrides = {"level_2": {"body": "Egen text för nivå två."}}
    level1 = generate_reminder_email_text(with_overrides(overrides))
    level2 = generate_reminder_email_text(dataclasses.replace(with_overrides(overrides), reminder_level=2))
    assert "Egen text för nivå två." not in level1
    assert "Vi vill påminna dig" in level1
    assert "Egen text för nivå två." in level2
    assert "Trots vår tidigare påminnelse" not in level2


class TestReminderPaymentReferenceMatchesThePdf:
  @pytest.mark.needs_stub("api.payment_files.service.generate_ocr_reference")
  def test_prints_the_ocr_reference_with_check_digit_when_the_invoice_is_paid_to_a_bankgiro(self) -> None:
    bg_company = make_company_settings(**{**company, "bankgiro": "123-4567"})
    data = reminder(**{**BASE, **NO_SURCHARGES, "company": bg_company})
    html = generate_reminder_email_html(data)
    text = generate_reminder_email_text(data)
    assert "Bankgiro:" in html
    assert "OCR/Referens:" in html
    assert "Meddelande:" not in html
    assert "Bankgiro: 123-4567" in text
    assert re.search(r"OCR/Referens: \d+", text)


class TestReminderGreetingIsHtmlEscaped:
  def test_never_lets_a_customer_name_inject_markup(self) -> None:
    hostile = make_customer(name="<img src=x onerror=alert(1)> AB", contact_person=None)
    html = generate_reminder_email_html(reminder(**{**BASE, **NO_SURCHARGES, "customer": hostile}))
    assert "<img src=x" not in html
    assert "Hej &lt;img src=x onerror=alert(1)&gt; AB," in html


# The reminder class of brand-mail-snapshots.test.ts at the previous pin.
SNAPSHOTS = json.loads((Path(__file__).parent / "snapshots" / "reminder_mail_bridge.json").read_text())
VERIFIED = make_brand()
UNVERIFIED = make_brand(sender_domain_status="pending")


def _accounted(text: str) -> bool:
  return re.search("accounted", text, re.IGNORECASE) is not None


@pytest.fixture
def brand(brand_for_company: BrandResolver) -> BrandResolver:
  brand_for_company.result = None
  return brand_for_company


def _reminder_data(action_url: str) -> ReminderEmailData:
  return ReminderEmailData(
    invoice=make_invoice(invoice_number="F-1001", invoice_date="2026-05-01", due_date="2026-06-01", total=1250, currency="SEK"),
    customer=make_customer(name="Erik Andersson", email="erik@example.se"),
    company=make_company_settings(company_name="Kund AB"),
    reminder_level=1,
    days_overdue=20,
    action_url=action_url,
    interest_amount=0,
    interest_rate=0,
    interest_from_date="2026-06-02",
    interest_days=0,
    reminder_fee=0,
  )


@pytest.mark.usefixtures("accounted_branding")
class TestReminderMail:
  @pytest.mark.asyncio
  async def test_branded_action_link_on_the_brand_home_domain_no_accounted_leakage(self, brand: BrandResolver) -> None:
    brand.result = VERIFIED
    sender = await get_sender_for_company("company-1")
    base_url = get_base_url_for_brand(sender.brand)
    data = _reminder_data(f"{base_url}/invoice-action/tok-1")
    html = generate_reminder_email_html(data)
    text = generate_reminder_email_text(data)
    assert sender.from_address == "noreply@post.siffra.se"
    assert "https://app.siffra.se/invoice-action/tok-1" in html
    assert not _accounted(html)
    assert "https://app.siffra.se/invoice-action/tok-1" in text

  @pytest.mark.asyncio
  async def test_unbranded_canonical_action_link_and_unchanged_output(self, brand: BrandResolver) -> None:
    sender = await get_sender_for_company("company-1")
    base_url = get_base_url_for_brand(sender.brand)
    html = generate_reminder_email_html(_reminder_data(f"{base_url}/invoice-action/tok-1"))
    assert sender.from_address is None
    assert "https://app.gnubok.se/invoice-action/tok-1" in html
    assert not _accounted(html)
    assert html == SNAPSHOTS["reminder mail (template class: reminder) > unbranded: canonical action link and unchanged output 1"]

  @pytest.mark.asyncio
  async def test_unverified_sender_domain_brand_link_but_platform_from_address(self, brand: BrandResolver) -> None:
    brand.result = UNVERIFIED
    sender = await get_sender_for_company("company-1")
    assert sender.from_address is None
    assert get_base_url_for_brand(sender.brand) == "https://app.siffra.se"
