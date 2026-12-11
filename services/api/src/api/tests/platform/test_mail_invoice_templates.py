"""Port of src/lib/email/__tests__/invoice-templates.test.ts.

Every render goes through invoicing's helpers (getAmountToPay, companyWithInvoicePaymentAccount,
customerGreetingName, buildInvoicePaymentRows), ported early by invoicing.api.01. The cases whose OCR reference row
needs purchasing's luhn.ts generateOcrReference carry needs_stub until purchasing lands.
"""

import re

import pytest
from api.invoices.seller_registered_office import seller_registered_office
from api.mailer.invoice_templates import (
  EditableTexts,
  InvoiceEmailCopyOf,
  InvoiceEmailData,
  InvoiceEmailOverrides,
  generate_invoice_email_html,
  generate_invoice_email_subject,
  generate_invoice_email_text,
  generate_payment_confirmation_email_html,
  generate_payment_confirmation_email_subject,
  generate_payment_confirmation_email_text,
  invoice_email_editable_texts,
)
from api.tests.fixtures.accounted_rows import make_company_settings, make_customer, make_invoice
from api.tests.port_manifest import behind_pin

company = make_company_settings(
  company_name="Acme AB",
  bank_name="SEB",
  clearing_number="5000",
  account_number="1234567",
  iban="SE45 5000 0000 0583 9825 7466",
  bic="ESSESESS",
  org_number="556677-8899",
  vat_number="SE556677889901",
  f_skatt=True,
)

invoice = make_invoice(invoice_number="1042", invoice_date="2026-05-22", due_date="2026-06-21", currency="SEK", total=12500)

sv_customer = make_customer(name="Erik Andersson", customer_type="individual", email="erik@example.se", language="sv")
en_customer = make_customer(name="Jane Doe", customer_type="individual", email="jane@example.com", language="en")


def data(inv=invoice, customer=sv_customer, comp=company, reply_to=None, overrides=None) -> InvoiceEmailData:
  return InvoiceEmailData(invoice=inv, customer=customer, company=comp, reply_to=reply_to, overrides=overrides)


def has(pattern: str, text: str) -> bool:
  return re.search(pattern, text) is not None


class TestSwedishCustomerDefault:
  def test_uses_swedish_chrome_in_html(self) -> None:
    html = generate_invoice_email_html(data())
    assert '<html lang="sv">' in html
    assert "Faktura från Acme AB" in html
    assert "Att betala:" in html
    assert "Betalningsinformation" in html
    assert "Hej Erik," in html
    assert "Med vänliga hälsningar," in html
    assert "Innehar F-skattsedel" in html

  def test_renders_the_total_with_explicit_sek_code_not_kr(self) -> None:
    html = generate_invoice_email_html(data())
    # sv-SE digit grouping: "12 500,00 SEK"
    assert has(r"12[\s\xa0]500,00 SEK", html)
    assert "kr" not in html

  def test_uses_swedish_subject(self) -> None:
    assert generate_invoice_email_subject(data()) == "Faktura 1042 från Acme AB"

  def test_uses_swedish_plain_text_body(self) -> None:
    text = generate_invoice_email_text(data())
    assert "Hej Erik," in text
    assert "Att betala:" in text
    assert "Förfallodatum:" in text
    assert "kr" not in text


class TestEnglishCustomer:
  def test_uses_english_chrome_in_html(self) -> None:
    html = generate_invoice_email_html(data(customer=en_customer))
    assert '<html lang="en">' in html
    assert "Invoice from Acme AB" in html
    assert "Total due:" in html
    assert "Payment information" in html
    assert "Hi Jane," in html
    assert "Kind regards," in html
    # F-skatt is statutory and stays Swedish in both locales.
    assert "Innehar F-skattsedel" in html

  def test_renders_the_total_with_explicit_sek_code_in_english_digit_grouping(self) -> None:
    html = generate_invoice_email_html(data(customer=en_customer))
    assert "12,500.00 SEK" in html
    assert "kr" not in html

  def test_uses_english_subject(self) -> None:
    assert generate_invoice_email_subject(data(customer=en_customer)) == "Invoice 1042 from Acme AB"

  def test_uses_english_plain_text_body(self) -> None:
    text = generate_invoice_email_text(data(customer=en_customer))
    assert "Hi Jane," in text
    assert "Total due:" in text
    assert "Due date:" in text
    assert "Thank you for your business" in text
    assert "kr" not in text


credit_invoice = make_invoice(
  invoice_number="1043", invoice_date="2026-05-22", due_date="2026-05-22", currency="SEK", total=-5000, credited_invoice_id="inv-orig"
)


class TestCreditNote:
  def test_translates_the_credit_note_body_in_english(self) -> None:
    html = generate_invoice_email_html(data(inv=credit_invoice, customer=make_customer(language="en")))
    assert "Credit note" in html
    assert "Attached you will find a credit note" in html

  def test_keeps_the_credit_note_body_in_swedish_for_sv_customers(self) -> None:
    html = generate_invoice_email_html(data(inv=credit_invoice, customer=make_customer(language="sv")))
    assert "Kreditfaktura" in html
    assert "Bifogat hittar du en kreditfaktura" in html


class TestNonSekCurrency:
  def test_writes_eur_code_with_the_chosen_locale_grouping(self) -> None:
    eur_invoice = make_invoice(invoice_number="1044", currency="EUR", total=1000)
    en_html = generate_invoice_email_html(data(inv=eur_invoice, customer=make_customer(language="en")))
    assert "1,000.00 EUR" in en_html
    sv_html = generate_invoice_email_html(data(inv=eur_invoice, customer=make_customer(language="sv")))
    assert has(r"1[\s\xa0]000,00 EUR", sv_html)


full_overrides = make_company_settings(
  company_name="Acme AB",
  invoice_email_texts={
    "sv": {
      "subject": "Er faktura {fakturanummer} – {företag}",
      "greeting": "Hejsan {förnamn}!",
      "body": "Här kommer månadens faktura.",
      "signoff": "Allt gott,",
    },
    "en": {"subject": "Your invoice {fakturanummer}", "greeting": "Hello {förnamn}!", "body": "Please find this month's invoice attached.", "signoff": "Best,"},
  },
)


class TestCustomEmailTexts:
  def test_renders_sv_overrides_in_the_html_variant_keeping_structural_parts(self) -> None:
    html = generate_invoice_email_html(data(comp=full_overrides, reply_to="faktura@acme.se"))
    assert "Hejsan Erik!" in html
    assert "Här kommer månadens faktura." in html
    assert "Allt gott," in html
    assert "Tack för ditt förtroende" not in html
    assert "Med vänliga hälsningar," not in html
    # Structural parts and the footer question line stay generated
    assert "Betalningsinformation" in html
    assert "Har du frågor om fakturan?" in html

  def test_renders_sv_overrides_in_the_text_variant(self) -> None:
    text = generate_invoice_email_text(data(comp=full_overrides))
    assert "Hejsan Erik!" in text
    assert "Här kommer månadens faktura." in text
    assert "Allt gott," in text
    assert "Med vänliga hälsningar," not in text

  def test_substitutes_placeholders_in_the_subject(self) -> None:
    assert generate_invoice_email_subject(data(comp=full_overrides)) == "Er faktura 1042 – Acme AB"

  def test_uses_the_en_overrides_for_english_customers(self) -> None:
    assert generate_invoice_email_subject(data(customer=en_customer, comp=full_overrides)) == "Your invoice 1042"
    assert "Hello Jane!" in generate_invoice_email_html(data(customer=en_customer, comp=full_overrides))

  def test_falls_back_per_language_sv_only_overrides_leave_english_customers_on_stock_texts(self) -> None:
    sv_only = make_company_settings(company_name="Acme AB", invoice_email_texts={"sv": {"body": "Här kommer fakturan."}})
    html = generate_invoice_email_html(data(customer=en_customer, comp=sv_only))
    assert "Hi Jane," in html
    assert "Thank you for your business" in html
    assert generate_invoice_email_subject(data(customer=en_customer, comp=sv_only)) == "Invoice 1042 from Acme AB"

  def test_falls_back_per_field_only_overridden_fields_change(self) -> None:
    body_only = make_company_settings(company_name="Acme AB", invoice_email_texts={"sv": {"body": "Här kommer fakturan."}})
    html = generate_invoice_email_html(data(comp=body_only))
    assert "Här kommer fakturan." in html
    assert "Hej Erik," in html
    assert "Med vänliga hälsningar," in html
    assert generate_invoice_email_subject(data(comp=body_only)) == "Faktura 1042 från Acme AB"

  def test_treats_whitespace_only_overrides_as_unset(self) -> None:
    blank = make_company_settings(company_name="Acme AB", invoice_email_texts={"sv": {"body": "   ", "subject": "\n"}})
    assert "Tack för ditt förtroende" in generate_invoice_email_html(data(comp=blank))
    assert generate_invoice_email_subject(data(comp=blank)) == "Faktura 1042 från Acme AB"

  def test_substitutes_all_six_placeholders_with_per_language_formatting(self) -> None:
    pattern = "{fakturanummer} {kundnamn} {förnamn} {företag} {förfallodatum} {belopp}"
    all_placeholders = make_company_settings(company_name="Acme AB", invoice_email_texts={"sv": {"body": pattern}, "en": {"body": pattern}})
    sv_text = generate_invoice_email_text(data(comp=all_placeholders))
    assert "1042 Erik Andersson Erik Acme AB 2026-06-21" in sv_text
    assert has(r"12[\s\xa0]500,00 SEK", sv_text)
    en_text = generate_invoice_email_text(data(customer=en_customer, comp=all_placeholders))
    assert "1042 Jane Doe Jane Acme AB 2026-06-21 12,500.00 SEK" in en_text

  def test_leaves_unknown_placeholders_literal(self) -> None:
    typo = make_company_settings(company_name="Acme AB", invoice_email_texts={"sv": {"subject": "Faktura {fakturanumer}", "body": "Se {bilaga}"}})
    assert generate_invoice_email_subject(data(comp=typo)) == "Faktura {fakturanumer}"
    assert "Se {bilaga}" in generate_invoice_email_text(data(comp=typo))

  def test_is_forgiving_about_placeholder_case_and_spacing(self) -> None:
    spaced = make_company_settings(company_name="Acme AB", invoice_email_texts={"sv": {"greeting": "Hej { Förnamn }!"}})
    assert "Hej Erik!" in generate_invoice_email_text(data(comp=spaced))

  def test_escapes_html_in_custom_texts_but_keeps_the_text_variant_verbatim(self) -> None:
    xss = make_company_settings(company_name="Acme AB", invoice_email_texts={"sv": {"body": '<script>alert(1)</script> & "quoted"'}})
    html = generate_invoice_email_html(data(comp=xss))
    assert "<script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt; &amp; &quot;quoted&quot;" in html
    assert '<script>alert(1)</script> & "quoted"' in generate_invoice_email_text(data(comp=xss))

  def test_escapes_substituted_placeholder_values_in_the_html_variant(self) -> None:
    tricky = make_customer(name="Björk & Söner <AB>", language="sv")
    with_name = make_company_settings(company_name="Acme AB", invoice_email_texts={"sv": {"body": "Till {kundnamn}."}})
    assert "Till Björk &amp; Söner &lt;AB&gt;." in generate_invoice_email_html(data(customer=tricky, comp=with_name))
    assert "Till Björk & Söner <AB>." in generate_invoice_email_text(data(customer=tricky, comp=with_name))

  def test_converts_newlines_in_the_body_to_br_in_html_and_keeps_them_in_text(self) -> None:
    multiline = make_company_settings(company_name="Acme AB", invoice_email_texts={"sv": {"body": "Rad 1\nRad 2"}})
    assert "Rad 1<br>Rad 2" in generate_invoice_email_html(data(comp=multiline))
    assert "Rad 1\nRad 2" in generate_invoice_email_text(data(comp=multiline))

  def test_flattens_newlines_in_a_custom_subject_header_injection(self) -> None:
    inject = make_company_settings(company_name="Acme AB", invoice_email_texts={"sv": {"subject": "Faktura {fakturanummer}\r\nBcc: attacker@example.com"}})
    subject = generate_invoice_email_subject(data(comp=inject))
    assert subject == "Faktura 1042 Bcc: attacker@example.com"
    assert not has(r"[\r\n]", subject)

  def test_does_not_re_substitute_placeholder_like_values_single_pass(self) -> None:
    weird = make_customer(name="{belopp} AB", language="sv")
    greet_by_name = make_company_settings(company_name="Acme AB", invoice_email_texts={"sv": {"greeting": "Hej {kundnamn}!"}})
    assert "Hej {belopp} AB!" in generate_invoice_email_text(data(customer=weird, comp=greet_by_name))

  def test_ignores_overrides_on_credit_notes(self) -> None:
    credit = make_invoice(invoice_number="1043", due_date="2026-05-22", currency="SEK", total=-5000, credited_invoice_id="inv-orig")
    html = generate_invoice_email_html(data(inv=credit, comp=full_overrides))
    assert "Bifogat hittar du en kreditfaktura" in html
    assert "Här kommer månadens faktura." not in html
    assert generate_invoice_email_subject(data(inv=credit, comp=full_overrides)) == "Kreditfaktura 1043 från Acme AB"

  def test_ignores_overrides_on_proforma_invoices(self) -> None:
    proforma = make_invoice(invoice_number="1044", document_type="proforma")
    html = generate_invoice_email_html(data(inv=proforma, comp=full_overrides))
    assert "Tack för ditt förtroende" in html
    assert "Här kommer månadens faktura." not in html
    assert generate_invoice_email_subject(data(inv=proforma, comp=full_overrides)) == "Proformafaktura 1044 från Acme AB"

  def test_ignores_overrides_on_delivery_notes(self) -> None:
    delivery_note = make_invoice(invoice_number="1045", document_type="delivery_note")
    assert "Här kommer månadens faktura." not in generate_invoice_email_html(data(inv=delivery_note, comp=full_overrides))
    assert generate_invoice_email_subject(data(inv=delivery_note, comp=full_overrides)) == "Följesedel 1045 från Acme AB"

  def test_ignores_overrides_on_quotes(self) -> None:
    quote = make_invoice(invoice_number="OF-001", document_type="quote", valid_until="2026-10-02", quote_status="open")
    html = generate_invoice_email_html(data(inv=quote, comp=full_overrides))
    assert "Bifogat hittar du vår offert" in html
    assert "Här kommer månadens faktura." not in html
    assert generate_invoice_email_subject(data(inv=quote, comp=full_overrides)) == "Offert OF-001 från Acme AB"


# The editor's "Redigera text för den här fakturan": one send's own subject and message.
company_texts = make_company_settings(
  company_name="Acme AB",
  invoice_email_texts={"sv": {"subject": "Er faktura {fakturanummer}", "greeting": "Hejsan {förnamn}!", "body": "Månadens faktura.", "signoff": "Allt gott,"}},
)
send_overrides = InvoiceEmailOverrides(subject="Faktura {fakturanummer} för maj", body="Hej igen!\nHär är majfakturan, {belopp}.")


class TestThisSendsOwnSubjectAndMessage:
  def test_wins_over_the_company_texts_in_the_subject_html_and_text_variants(self) -> None:
    d = data(comp=company_texts, overrides=send_overrides)
    assert generate_invoice_email_subject(d) == "Faktura 1042 för maj"
    html = generate_invoice_email_html(d)
    assert has(r"Hej igen!<br>Här är majfakturan, 12[\s\xa0]500,00 SEK\.", html)
    assert "Månadens faktura." not in html
    # Only the subject and the message are replaced.
    assert "Hejsan Erik!" in html
    assert "Allt gott," in html
    assert has(r"Hej igen!\nHär är majfakturan, 12[\s\xa0]500,00 SEK\.", generate_invoice_email_text(d))

  def test_replaces_the_stock_texts_when_the_company_has_none(self) -> None:
    d = data(overrides=send_overrides)
    assert generate_invoice_email_subject(d) == "Faktura 1042 för maj"
    assert "Tack för ditt förtroende" not in generate_invoice_email_html(d)

  def test_applies_to_every_document_type_the_user_wrote_it_for_this_one(self) -> None:
    credit = make_invoice(invoice_number="1043", total=-5000, credited_invoice_id="inv-orig")
    d = data(inv=credit, comp=company_texts, overrides=send_overrides)
    assert generate_invoice_email_subject(d) == "Faktura 1043 för maj"
    assert "Hej igen!" in generate_invoice_email_html(d)

  def test_treats_empty_whitespace_only_and_null_overrides_as_none(self) -> None:
    for blank in ("", "   ", None):
      d = data(comp=company_texts, overrides=InvoiceEmailOverrides(subject=blank, body=blank))
      assert generate_invoice_email_subject(d) == "Er faktura 1042"
      assert "Månadens faktura." in generate_invoice_email_html(d)

  def test_escapes_the_message_in_html_and_keeps_the_subject_on_one_line(self) -> None:
    d = data(overrides=InvoiceEmailOverrides(subject="Faktura\r\nBcc: x@example.test", body="<b>Hej</b>"))
    assert generate_invoice_email_subject(d) == "Faktura Bcc: x@example.test"
    html = generate_invoice_email_html(d)
    assert "&lt;b&gt;Hej&lt;/b&gt;" in html
    assert "<b>Hej</b>" not in html


# What "Redigera text för den här fakturan" starts from: the texts with their placeholders, so the edited subject
# gets the number the send allocates rather than the preview's predicted one.
class TestInvoiceEmailEditableTexts:
  def test_is_the_stock_subject_and_message_with_the_placeholders_left_in(self) -> None:
    assert invoice_email_editable_texts(data()) == EditableTexts(
      subject="Faktura {fakturanummer} från {företag}", body="Tack för ditt förtroende! Bifogat hittar du din faktura."
    )
    assert invoice_email_editable_texts(data(customer=en_customer)) == EditableTexts(
      subject="Invoice {fakturanummer} from {företag}", body="Thank you for your business. Attached you will find your invoice."
    )

  def test_is_the_company_text_unsubstituted_when_one_is_set(self) -> None:
    texts = make_company_settings(
      company_name="Acme AB", invoice_email_texts={"sv": {"subject": "Er faktura {fakturanummer}", "body": "Månadens faktura, {belopp}."}}
    )
    assert invoice_email_editable_texts(data(comp=texts)) == EditableTexts(subject="Er faktura {fakturanummer}", body="Månadens faktura, {belopp}.")

  def test_is_this_sends_own_text_when_given(self) -> None:
    d = data(overrides=InvoiceEmailOverrides(subject=" Hej {förnamn} ", body=None))
    assert invoice_email_editable_texts(d) == EditableTexts(subject="Hej {förnamn}", body="Tack för ditt förtroende! Bifogat hittar du din faktura.")

  def test_names_the_document_type_a_quote_keeps_its_own_stock_message(self) -> None:
    quote = make_invoice(invoice_number="OF-001", due_date="2026-10-02", valid_until="2026-10-02", document_type="quote")
    texts = invoice_email_editable_texts(data(inv=quote))
    assert texts.subject == "Offert {fakturanummer} från {företag}"
    assert "Offerten är giltig till 2026-10-02" in texts.body


# A quote (offert) is not a payment request: the mail states the expiry instead of a due date and carries no
# payment details or pay-online CTA.
quote = make_invoice(
  invoice_number="OF-001",
  invoice_date="2026-09-02",
  due_date="2026-10-02",
  valid_until="2026-10-02",
  quote_status="open",
  document_type="quote",
  currency="SEK",
  total=12500,
  payment_link_url="https://buy.stripe.com/test_quote",
)


class TestQuote:
  def test_uses_the_swedish_quote_subject(self) -> None:
    assert generate_invoice_email_subject(data(inv=quote)) == "Offert OF-001 från Acme AB"

  def test_uses_the_english_quote_subject(self) -> None:
    assert generate_invoice_email_subject(data(inv=quote, customer=en_customer)) == "Quote OF-001 from Acme AB"

  def test_sv_html_attached_quote_giltig_till_no_payment_section_and_no_pay_online_button(self) -> None:
    html = generate_invoice_email_html(data(inv=quote, reply_to="faktura@acme.se"))
    assert "Offert från Acme AB" in html
    assert "Offertnummer:" in html
    assert "Offertdatum:" in html
    assert "Bifogat hittar du vår offert. Offerten är giltig till 2026-10-02." in html
    assert "Giltig till:" in html
    assert "2026-10-02" in html
    assert "Förfallodatum:" not in html
    assert "Betalningsinformation" not in html
    assert "Betala online" not in html
    assert "buy.stripe.com" not in html
    assert "Har du frågor om offerten?" in html
    assert "Har du frågor om fakturan?" not in html

  def test_en_html_attached_quote_valid_until_no_payment_section_and_no_pay_online_button(self) -> None:
    html = generate_invoice_email_html(data(inv=quote, customer=en_customer, reply_to="faktura@acme.se"))
    assert "Quote from Acme AB" in html
    assert "Quote number:" in html
    assert "Attached you will find our quote. The quote is valid until 2026-10-02." in html
    assert "Valid until:" in html
    assert "Due date:" not in html
    assert "Payment information" not in html
    assert "Pay online" not in html
    assert "Questions about the quote?" in html

  def test_plain_text_mirrors_the_html_in_both_languages(self) -> None:
    sv = generate_invoice_email_text(data(inv=quote))
    assert "Offert från Acme AB" in sv
    assert "Offerten är giltig till 2026-10-02." in sv
    assert "Giltig till: 2026-10-02" in sv
    assert "Förfallodatum:" not in sv
    assert "Betalningsinformation" not in sv
    assert "Betala online" not in sv
    assert "buy.stripe.com" not in sv

    en = generate_invoice_email_text(data(inv=quote, customer=en_customer))
    assert "Quote from Acme AB" in en
    assert "The quote is valid until 2026-10-02." in en
    assert "Valid until: 2026-10-02" in en
    assert "Due date:" not in en
    assert "Payment information" not in en
    assert "Pay online" not in en

  def test_falls_back_to_due_date_when_valid_until_is_missing_on_an_older_row(self) -> None:
    legacy = make_invoice(**{**quote, "valid_until": None})
    assert "Giltig till: 2026-10-02" in generate_invoice_email_text(data(inv=legacy))

  # The grand total sits right above the "not a payment request" notice, so it must not be labelled as an amount
  # due.
  def test_labels_the_total_summa_total_never_att_betala_total_due(self) -> None:
    sv_html = generate_invoice_email_html(data(inv=quote))
    sv_text = generate_invoice_email_text(data(inv=quote))
    assert "Summa:" in sv_html
    assert "Att betala" not in sv_html
    assert "Summa: 12\xa0500,00 SEK" in sv_text
    assert "Att betala" not in sv_text

    en_html = generate_invoice_email_html(data(inv=quote, customer=en_customer))
    en_text = generate_invoice_email_text(data(inv=quote, customer=en_customer))
    assert "Total:" in en_html
    assert "Total due" not in en_html
    assert "Total: 12,500.00 SEK" in en_text
    assert "Total due" not in en_text


LINK_URL = "https://buy.stripe.com/test_abc123"


class TestPaymentLink:
  def test_renders_a_pay_online_button_in_html_and_the_url_in_plain_text_when_set(self) -> None:
    linked = make_invoice(invoice_number="1042", payment_link_url=LINK_URL)
    html = generate_invoice_email_html(data(inv=linked))
    assert f'href="{LINK_URL}"' in html
    assert "Betala online" in html
    assert f"Betala online: {LINK_URL}" in generate_invoice_email_text(data(inv=linked))

  def test_uses_the_english_label_for_english_customers(self) -> None:
    linked = make_invoice(invoice_number="1042", payment_link_url=LINK_URL)
    html = generate_invoice_email_html(data(inv=linked, customer=en_customer))
    assert "Pay online" in html
    assert "Betala online" not in html

  def test_omits_the_button_when_no_link_is_set(self) -> None:
    assert "Betala online" not in generate_invoice_email_html(data())
    assert "Betala online" not in generate_invoice_email_text(data())

  def test_hides_the_button_on_credit_notes_even_if_a_link_is_present_on_the_row(self) -> None:
    credit_note = make_invoice(invoice_number="1043", credited_invoice_id="inv-orig", total=-5000, payment_link_url=LINK_URL)
    assert "Betala online" not in generate_invoice_email_html(data(inv=credit_note))

  def test_escapes_quote_characters_in_the_url_for_the_href_attribute(self) -> None:
    linked = make_invoice(invoice_number="1042", payment_link_url='https://pay.example.se/x?a="onmouseover=alert(1)')
    html = generate_invoice_email_html(data(inv=linked))
    assert 'a="onmouseover' not in html
    assert "&quot;onmouseover=alert(1)" in html


# The payer-number row comes from buildInvoicePaymentRows at the pin (invoicing's delta of payment-rows.ts).
PAYMENT_ROWS_AT_PIN = behind_pin("files", "src/lib/invoices/payment-rows.ts", "the Autogiro payer-number row")


class TestAutogiroSaysItIsDebitedNeverAsksToBePaid:
  sv_customer = make_customer(name="Erik Andersson", customer_type="individual", email="erik@example.se", language="sv")
  bg_company = make_company_settings(**{**company, "bankgiro": "123-4567", "swish": "1234567890", "invoice_show_swish": True})
  autogiro_invoice = make_invoice(
    invoice_number="1042", due_date="2026-06-21", total=12500, autogiro_payer_number="556677", payment_link_url="https://buy.stripe.com/test_abc123"
  )

  @PAYMENT_ROWS_AT_PIN
  def test_html_the_autogiro_heading_the_sentence_and_the_payer_number_no_giro_ocr_account_or_pay_online_button(self) -> None:
    html = generate_invoice_email_html(data(inv=self.autogiro_invoice, customer=self.sv_customer, comp=self.bg_company))
    assert "Autogiro" in html
    assert "Beloppet dras från ditt konto via Autogiro på förfallodagen." in html
    assert "Betalarnummer:" in html
    assert "556677" in html
    assert "Betalningsinformation" not in html
    assert "Bankgiro:" not in html
    assert "OCR/Referens:" not in html
    assert "Bankkonto:" not in html
    assert "Swish:" not in html
    assert "Betala online" not in html
    # The amount still shows.
    assert "Att betala:" in html
    assert has(r"12[\s\xa0]500,00 SEK", html)

  @PAYMENT_ROWS_AT_PIN
  def test_plain_text_says_the_same(self) -> None:
    text = generate_invoice_email_text(data(inv=self.autogiro_invoice, customer=self.sv_customer, comp=self.bg_company))
    assert "Autogiro:\nBeloppet dras från ditt konto via Autogiro på förfallodagen.\nBetalarnummer: 556677\n" in text
    assert "Bankgiro:" not in text
    assert "OCR/Referens:" not in text
    assert "Betala online" not in text
    assert "Att betala:" in text

  @PAYMENT_ROWS_AT_PIN
  def test_english_for_an_english_customer(self) -> None:
    en = make_customer(name="Jane Doe", customer_type="individual", email="jane@example.com", language="en")
    html = generate_invoice_email_html(data(inv=self.autogiro_invoice, customer=en, comp=self.bg_company))
    assert "The amount is debited from your account by Autogiro on the due date." in html
    assert "Payer number:" in html
    assert "Payment information" not in html
    assert "Pay online" not in html
    text = generate_invoice_email_text(data(inv=self.autogiro_invoice, customer=en, comp=self.bg_company))
    assert "Payer number: 556677" in text

  def test_a_credit_note_carries_no_payment_block_at_all_payer_number_or_not(self) -> None:
    credit_note = make_invoice(invoice_number="1043", credited_invoice_id="inv-orig", total=-5000, autogiro_payer_number="556677")
    html = generate_invoice_email_html(data(inv=credit_note, customer=self.sv_customer, comp=self.bg_company))
    assert "Autogiro" not in html
    assert "Betalarnummer" not in html


class TestOresavrundningAttBetalaMatchesThePdf:
  def test_rounds_the_sek_total_to_whole_kronor_when_rounding_is_on_company_default(self) -> None:
    ore_invoice = make_invoice(invoice_number="1042", total=1234.56)
    html = generate_invoice_email_html(data(inv=ore_invoice))
    assert has(r"1[\s\xa0]235,00 SEK", html)
    assert "234,56" not in html
    assert has(r"Att betala: 1[\s\xa0]235,00 SEK", generate_invoice_email_text(data(inv=ore_invoice)))

  def test_keeps_the_exact_ore_when_the_per_invoice_flag_turns_rounding_off(self) -> None:
    exact = make_invoice(invoice_number="1042", total=1234.56, ore_rounding=False)
    html = generate_invoice_email_html(data(inv=exact))
    assert has(r"1[\s\xa0]234,56 SEK", html)
    assert not has(r"1[\s\xa0]235,00 SEK", html)

  def test_does_not_round_non_sek_invoices(self) -> None:
    eur = make_invoice(invoice_number="1042", currency="EUR", total=1234.56)
    assert has(r"1[\s\xa0]234,56 EUR", generate_invoice_email_text(data(inv=eur)))

  def test_uses_the_matching_eur_payment_account_in_both_email_variants(self) -> None:
    eur = make_invoice(invoice_number="1042", currency="EUR", total=1234.56)
    multi_currency = make_company_settings(
      bank_name="Legacy SEK Bank",
      clearing_number="5037",
      account_number="1231231",
      iban="SE0011111111111111111111",
      bic="NDEASESS",
      invoice_payment_accounts={
        "EUR": {
          "bank_name": "Mock ASPSP",
          "clearing_number": None,
          "account_number": None,
          "bankgiro": None,
          "plusgiro": None,
          "swish": None,
          "iban": "SE4550000000058398257466",
          "bic": "ESSESESS",
        }
      },
    )
    d = data(inv=eur, comp=multi_currency)
    # An IBAN payee prints IBAN and BIC; the bank name only rides along with a domestic account number (the merged
    # Bankkonto row).
    for rendered in (generate_invoice_email_html(d), generate_invoice_email_text(d)):
      assert "SE45 5000 0000 0583 9825 7466" in rendered
      assert "ESSESESS" in rendered
      assert "Legacy SEK Bank" not in rendered
      assert "5037-1231231" not in rendered
      assert "SE00 1111 1111 1111 1111 1111" not in rendered
      assert "NDEASESS" not in rendered

  def test_subtracts_the_rot_rut_deduction_so_the_email_states_what_the_customer_owes(self) -> None:
    rot = make_invoice(invoice_number="1042", total=1234.56, deduction_total=500)
    assert "735,00 SEK" in generate_invoice_email_html(data(inv=rot))
    assert "Att betala: 735,00 SEK" in generate_invoice_email_text(data(inv=rot))

  def test_uses_the_rounded_amount_for_the_belopp_placeholder(self) -> None:
    with_belopp = make_company_settings(company_name="Acme AB", invoice_email_texts={"sv": {"body": "Summa: {belopp}"}})
    ore_invoice = make_invoice(invoice_number="1042", total=1234.56)
    assert has(r"Summa: 1[\s\xa0]235,00 SEK", generate_invoice_email_text(data(inv=ore_invoice, comp=with_belopp)))


# #1693: the betalningsbekräftelse mail. Customer-language driven like the invoice mail, but it never lists payment
# details (nothing is due) and never applies the company's custom invoice texts.
paid_invoice = make_invoice(
  invoice_number="1042",
  invoice_date="2026-05-22",
  currency="SEK",
  total=12500,
  status="paid",
  paid_amount=12500,
  remaining_amount=0,
  paid_at="2026-06-10T12:00:00+00:00",
)
custom_text = make_company_settings(company_name="Acme AB", invoice_email_texts={"sv": {"subject": "Egen rubrik {fakturanummer}", "body": "Egen text"}})


class TestPaymentConfirmationSwedishCustomer:
  def _data(self, **kw) -> InvoiceEmailData:
    return data(inv=kw.get("inv", paid_invoice), comp=kw.get("comp", company))

  def test_subject_names_the_invoice_and_the_sender(self) -> None:
    assert generate_payment_confirmation_email_subject(self._data()) == "Betalningsbekräftelse för faktura 1042 från Acme AB"

  def test_html_confirms_the_payment_with_date_and_amount_without_payment_details(self) -> None:
    html = generate_payment_confirmation_email_html(self._data())
    assert '<html lang="sv">' in html
    assert "Betalningsbekräftelse från Acme AB" in html
    assert "Hej Erik," in html
    assert "faktura 1042 är betald i sin helhet" in html
    assert "2026-06-10" in html
    assert "12\xa0500,00 SEK" in html
    assert "Betalningsinformation" not in html
    assert "Att betala:" not in html

  def test_text_mirrors_the_html(self) -> None:
    text = generate_payment_confirmation_email_text(self._data())
    assert "Betalningsbekräftelse från Acme AB" in text
    assert "Betald: 2026-06-10" in text
    assert "Betalt belopp: 12\xa0500,00 SEK" in text
    assert "IBAN" not in text

  def test_ignores_the_company_custom_invoice_texts(self) -> None:
    assert generate_payment_confirmation_email_subject(self._data(comp=custom_text)) == "Betalningsbekräftelse för faktura 1042 från Acme AB"
    assert "Egen text" not in generate_payment_confirmation_email_html(self._data(comp=custom_text))

  def test_omits_the_paid_date_when_paid_at_was_never_recorded(self) -> None:
    text = generate_payment_confirmation_email_text(self._data(inv={**paid_invoice, "paid_at": None}))
    assert "Betald:" not in text
    assert "Betalt belopp:" in text


class TestPaymentConfirmationEnglishCustomer:
  def test_uses_english_chrome(self) -> None:
    customer = make_customer(name="John Smith", customer_type="individual", email="john@example.com", language="en")
    d = data(inv=paid_invoice, customer=customer)
    assert generate_payment_confirmation_email_subject(d) == "Payment confirmation for invoice 1042 from Acme AB"
    html = generate_payment_confirmation_email_html(d)
    assert '<html lang="en">' in html
    assert "Hi John," in html
    assert "invoice 1042 has been paid in full" in html
    assert "12,500.00 SEK" in html
    text = generate_payment_confirmation_email_text(d)
    assert "Paid on: 2026-06-10" in text
    assert "Amount paid: 12,500.00 SEK" in text


class TestGreetingName:
  """Issue: "Hej {förnamn}" printed the first word of the firm."""

  def test_greets_by_the_contact_person_first_name_when_one_is_set(self) -> None:
    customer = make_customer(name="Exempel Bygg AB", contact_person="Anna Svensson", language="sv")
    assert "Hej Anna," in generate_invoice_email_html(data(customer=customer))
    assert "Hej Anna," in generate_invoice_email_text(data(customer=customer))

  def test_greets_a_company_without_a_contact_person_by_its_full_name_never_a_truncated_one(self) -> None:
    customer = make_customer(name="Exempel Bygg AB", contact_person=None, language="sv")
    html = generate_invoice_email_html(data(customer=customer))
    assert "Hej Exempel Bygg AB," in html
    assert "Hej Exempel," not in html

  def test_feeds_the_same_name_into_the_fornamn_placeholder_of_custom_texts(self) -> None:
    customer = make_customer(name="Exempel Bygg AB", contact_person="Anna Svensson", language="sv")
    custom = make_company_settings(**{**company, "invoice_email_texts": {"sv": {"greeting": "Hejsan {förnamn}!"}}})
    assert "Hejsan Anna!" in generate_invoice_email_text(data(customer=customer, comp=custom))


class TestPaymentReferenceMatchesThePdfPaymentBox:
  @pytest.mark.needs_stub("api.payment_files.service.generate_ocr_reference")
  def test_shows_the_bankgiro_and_the_ocr_reference_with_its_luhn_check_digit_exactly_like_the_pdf(self) -> None:
    bg = make_company_settings(**{**company, "bankgiro": "123-4567"})
    html = generate_invoice_email_html(data(comp=bg))
    text = generate_invoice_email_text(data(comp=bg))
    assert "Bankgiro:" in html
    assert "123-4567" in html
    # 1042 + Luhn check digit 1 = 10421: the "extra digit" is the check digit.
    assert "OCR/Referens:" in html
    assert "10421" in html
    assert "Meddelande:" not in html
    assert "Bankgiro: 123-4567" in text
    assert "OCR/Referens: 10421" in text

  def test_falls_back_to_the_invoice_number_as_a_plain_message_when_the_pdf_prints_no_ocr(self) -> None:
    # No bankgiro/plusgiro: the PDF has no OCR row, so the email must not invent a reference the faktura does not
    # carry.
    html = generate_invoice_email_html(data())
    assert "Meddelande:" in html
    assert "1042" in html
    assert "OCR/Referens:" not in html
    assert "10421" not in html
    # OCR switched off in settings: same fallback.
    off = make_company_settings(**{**company, "bankgiro": "123-4567", "invoice_show_ocr": False})
    assert "Meddelande: 1042" in generate_invoice_email_text(data(comp=off))

  def test_hides_a_bankgiro_the_company_chose_not_to_print_and_with_it_the_ocr(self) -> None:
    hidden = make_company_settings(**{**company, "bankgiro": "123-4567", "invoice_show_bankgiro": False})
    html = generate_invoice_email_html(data(comp=hidden))
    assert "Bankgiro:" not in html
    # The PDF prints no OCR row without a printed giro, so the email falls back to the invoice number as a plain
    # message, like the PDF.
    assert "OCR/Referens:" not in html
    assert "Meddelande:" in html
    assert "Meddelande: 1042" in generate_invoice_email_text(data(comp=hidden))

  @pytest.mark.needs_stub("api.payment_files.service.generate_ocr_reference")
  def test_keeps_the_ocr_when_the_bankgiro_is_hidden_but_a_plusgiro_prints(self) -> None:
    plusgiro = make_company_settings(**{**company, "bankgiro": "123-4567", "invoice_show_bankgiro": False, "plusgiro": "12 34 56-7"})
    html = generate_invoice_email_html(data(comp=plusgiro))
    assert "Bankgiro:" not in html
    assert "Plusgiro:" in html
    assert "OCR/Referens:" in html
    assert "Meddelande:" not in html

  def test_never_shows_an_ocr_reference_to_an_english_language_customer(self) -> None:
    bg = make_company_settings(**{**company, "bankgiro": "123-4567"})
    html = generate_invoice_email_html(data(customer=en_customer, comp=bg))
    assert "Reference:" in html
    assert "1042" in html
    assert "10421" not in html


class TestSvaraDirektOnlyWhenAReplyToIsSet:
  def test_prints_the_line_when_the_message_carries_a_reply_address(self) -> None:
    d = data(reply_to="faktura@acme.se")
    assert "Svara direkt på detta mejl" in generate_invoice_email_html(d)
    assert "Svara direkt på detta mejl" in generate_invoice_email_text(d)
    assert "Svara direkt på detta mejl" in generate_payment_confirmation_email_html(d)
    assert "Svara direkt på detta mejl" in generate_payment_confirmation_email_text(d)

  def test_drops_the_line_when_no_reply_address_resolved_replies_would_hit_the_noreply_sender(self) -> None:
    d = data()
    assert "Svara direkt" not in generate_invoice_email_html(d)
    assert "Svara direkt" not in generate_invoice_email_text(d)
    assert "Svara direkt" not in generate_payment_confirmation_email_html(d)
    assert "Svara direkt" not in generate_payment_confirmation_email_text(data(reply_to=None))
    # The sign-off block is still there.
    assert "Med vänliga hälsningar," in generate_invoice_email_text(d)


class TestPaymentValuesAreHtmlEscapedInTheEmailBody:
  def test_never_lets_a_payment_setting_inject_markup(self) -> None:
    customer = make_customer(name="Erik Andersson", customer_type="individual", language="sv")
    hostile = make_company_settings(**{**company, "bank_name": "<img src=x onerror=alert(1)>Bank & Co"})
    html = generate_invoice_email_html(data(customer=customer, comp=hostile))
    assert "<img src=x" not in html
    assert "&lt;img src=x onerror=alert(1)&gt;Bank &amp; Co" in html
    # The plain-text variant is not HTML and stays verbatim.
    assert "Bank & Co" in generate_invoice_email_text(data(customer=customer, comp=hostile))


hostile_customer = make_customer(name="<b>Evil</b> & Co AB", contact_person=None, language="sv")


class TestGreetingNamesAreHtmlEscaped:
  def test_escapes_the_stock_greeting_in_the_invoice_email(self) -> None:
    html = generate_invoice_email_html(data(customer=hostile_customer))
    assert "Hej &lt;b&gt;Evil&lt;/b&gt; &amp; Co AB," in html
    assert "<b>Evil</b>" not in html

  def test_escapes_the_fornamn_placeholder_inside_a_custom_greeting(self) -> None:
    custom = make_company_settings(**{**company, "invoice_email_texts": {"sv": {"greeting": "Hejsan {förnamn}!"}}})
    html = generate_invoice_email_html(data(customer=hostile_customer, comp=custom))
    assert "Hejsan &lt;b&gt;Evil&lt;/b&gt; &amp; Co AB!" in html
    assert "<b>Evil</b>" not in html

  def test_escapes_the_greeting_in_the_payment_confirmation(self) -> None:
    assert "<b>Evil</b>" not in generate_payment_confirmation_email_html(data(customer=hostile_customer))


class TestPaymentRowsAreThePdfPaymentBoxRows:
  def test_prints_the_bank_and_the_account_as_one_bankkonto_row(self) -> None:
    text = generate_invoice_email_text(data())
    assert "Bankkonto: SEB, 5000-1234567" in text
    assert "Kontonummer:" not in text
    assert "Bank: SEB" not in text

  @pytest.mark.needs_stub("api.payment_files.service.generate_ocr_reference")
  def test_prints_no_half_account_clearing_without_account_number_is_no_row_like_on_the_pdf(self) -> None:
    half = make_company_settings(**{**company, "account_number": None, "bankgiro": "123-4567"})
    text = generate_invoice_email_text(data(comp=half))
    assert "Bankkonto:" not in text
    assert "5000-" not in text

  def test_keeps_the_payment_link_out_of_the_rows_the_email_has_its_own_button_and_line(self) -> None:
    linked = make_invoice(**{**invoice, "payment_link_url": "https://pay.example.test/x"})
    assert len(re.findall("Betala online", generate_invoice_email_html(data(inv=linked)))) == 1
    assert len(re.findall("Betala online", generate_invoice_email_text(data(inv=linked)))) == 1


class TestResendCopy:
  """crm#1339"""

  copy_of = InvoiceEmailCopyOf(sent_at="2026-06-01T08:00:00.000Z")

  @staticmethod
  def copy(inv=invoice, customer=sv_customer, comp=company, copy_of: InvoiceEmailCopyOf | None = None) -> InvoiceEmailData:
    return InvoiceEmailData(invoice=inv, customer=customer, company=comp, copy_of=copy_of)

  def test_marks_the_swedish_subject_as_a_copy(self) -> None:
    assert generate_invoice_email_subject(self.copy(copy_of=self.copy_of)) == "Kopia: Faktura 1042 från Acme AB"

  def test_says_in_both_variants_when_the_original_went_out(self) -> None:
    mail = self.copy(copy_of=self.copy_of)
    notice = "Det här är en kopia av faktura 1042 som skickades 2026-06-01."
    assert notice in generate_invoice_email_html(mail)
    assert notice in generate_invoice_email_text(mail)

  def test_dates_the_original_by_the_swedish_calendar_day_not_utc(self) -> None:
    html = generate_invoice_email_html(self.copy(copy_of=InvoiceEmailCopyOf(sent_at="2026-05-31T22:30:00.000Z")))
    assert "som skickades 2026-06-01." in html

  def test_leaves_the_date_out_when_the_original_has_none(self) -> None:
    html = generate_invoice_email_html(self.copy(copy_of=InvoiceEmailCopyOf(sent_at=None)))
    assert "Det här är en kopia av faktura 1042." in html

  def test_uses_english_for_an_english_customer(self) -> None:
    mail = self.copy(customer=en_customer, copy_of=self.copy_of)
    assert generate_invoice_email_subject(mail) == "Copy: Invoice 1042 from Acme AB"
    assert "This is a copy of invoice 1042, sent on 2026-06-01." in generate_invoice_email_text(mail)

  def test_prefixes_the_companys_own_subject_text(self) -> None:
    custom_company = make_company_settings(company_name="Acme AB", invoice_email_texts={"sv": {"subject": "Er faktura {fakturanummer}"}})
    assert generate_invoice_email_subject(self.copy(comp=custom_company, copy_of=self.copy_of)) == "Kopia: Er faktura 1042"

  def test_names_a_credit_note_as_a_kreditfaktura(self) -> None:
    credit = make_invoice(invoice_number="1043", total=-5000, credited_invoice_id="inv-orig")
    mail = self.copy(inv=credit, copy_of=self.copy_of)
    assert generate_invoice_email_subject(mail) == "Kopia: Kreditfaktura 1043 från Acme AB"
    assert "Det här är en kopia av kreditfaktura 1043 som skickades 2026-06-01." in generate_invoice_email_html(mail)

  def test_adds_nothing_to_an_ordinary_send(self) -> None:
    mail = self.copy()
    assert generate_invoice_email_subject(mail) == "Faktura 1042 från Acme AB"
    assert "kopia" not in generate_invoice_email_html(mail)
    assert "kopia" not in generate_invoice_email_text(mail)


def _ab(**overrides: object) -> dict:
  return make_company_settings(
    **{
      "entity_type": "aktiebolag",
      "company_name": "Exempel AB",
      "org_number": "5566778899",
      "vat_registered": True,
      "vat_number": "SE556677889901",
      "f_skatt": True,
      "city": "Solna",
      "registered_office": "Stockholm",
      **overrides,
    }
  )


class TestEmailFootersPrintSate:
  """crm#1604. The e-mail describe of src/lib/invoices/__tests__/seller-registered-office.test.ts (invoicing.api.26,
  whose säte helper platform.delta.04 ported early): run here with the footer it covers; the owner ports the rest."""

  sate_invoice = make_invoice(id="inv-1", invoice_number="1001", status="sent", currency="SEK", subtotal=1000, vat_rate=25, vat_amount=250, total=1250)

  @staticmethod
  def _customer(language: str) -> dict:
    return make_customer(name="Kund AB", customer_type="swedish_business", email="kund@example.se", language=language)

  def test_seller_registered_office_is_the_stored_sate_of_a_legal_person_never_the_postal_town(self) -> None:
    assert seller_registered_office(_ab(registered_office="  Stockholm ")) == "Stockholm"
    assert seller_registered_office(_ab(entity_type="ekonomisk_forening")) == "Stockholm"
    assert seller_registered_office(_ab(registered_office=None)) is None
    assert seller_registered_office(_ab(registered_office="   ")) is None
    assert seller_registered_office(_ab(entity_type="enskild_firma")) is None

  def test_adds_the_sate_to_the_html_and_plain_text_invoice_email(self) -> None:
    mail = data(inv=self.sate_invoice, customer=self._customer("sv"), comp=_ab())
    assert "Org.nr: 5566778899 | Säte: Stockholm" in generate_invoice_email_html(mail)
    assert "Org.nr: 5566778899 | Säte: Stockholm | VAT: SE556677889901" in generate_invoice_email_text(mail)

  def test_uses_the_english_label_on_an_english_email_and_escapes_the_value(self) -> None:
    html = generate_invoice_email_html(data(inv=self.sate_invoice, customer=self._customer("en"), comp=_ab(registered_office="Malmö <b>")))
    assert "Registered office: Malmö &lt;b&gt;" in html
    assert "Malmö <b>" not in html

  def test_adds_the_sate_to_the_payment_confirmation_email(self) -> None:
    mail = data(inv=self.sate_invoice, customer=self._customer("sv"), comp=_ab())
    assert "| Säte: Stockholm" in generate_payment_confirmation_email_html(mail)
    assert "| Säte: Stockholm" in generate_payment_confirmation_email_text(mail)

  def test_leaves_the_footer_unchanged_when_no_sate_is_set(self) -> None:
    mail = data(inv=self.sate_invoice, customer=self._customer("sv"), comp=_ab(registered_office=None))
    assert "Säte" not in generate_invoice_email_html(mail)
    assert "Org.nr: 5566778899 | VAT: SE556677889901" in generate_invoice_email_text(mail)
