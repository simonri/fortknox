"""Port of src/lib/reminders/__tests__/templates.test.ts (byte parity with Node: tests/parity/invoicing/test_parity_reminders.py)."""

import re
from decimal import Decimal
from typing import Any

from api.invoices.reminders_templates import REMINDER_EMAIL_DEFAULT_TEXTS, RenderedReminderEmail, render_reminder_email

INVOICE: dict[str, Any] = {
  "invoice_number": "F-1042",
  "invoice_date": "2026-11-02",
  "due_date": "2026-12-02",
  "status": "sent",
  "total": 12500,
  "currency": "SEK",
  "document_type": "invoice",
}
COMPANY: dict[str, Any] = {"company_name": "Säljaren AB", "bankgiro": "123-4567", "org_number": "5566778899", "entity_type": "aktiebolag"}
ENGLISH = {"name": "Kund AB", "language": "en"}


def mail(**overrides: Any) -> RenderedReminderEmail:
  values: dict[str, Any] = {
    "level": 1,
    "invoice": INVOICE,
    "customer": {"name": "Kund AB", "contact_person": None},
    "company": COMPANY,
    "amount": 2500,
    "remaining": 2500,
    "pay_by": "2027-01-24",
    "overdue_days": 15,
    "action_url": "https://app.fortknox.example/invoice-action/tok123",
    "reply_to": "faktura@saljaren.se",
    **overrides,
  }
  return render_reminder_email(**{**values, "amount": Decimal(values["amount"]), "remaining": Decimal(values["remaining"])})


class TestAmounts:
  def test_asks_for_what_is_left_to_pay_not_the_original_total(self) -> None:
    assert re.fullmatch(r"Vänlig påminnelse: Faktura F-1042 - 2\s500,00\sSEK", mail().subject)
    assert re.search(r"Att betala: 2\s500,00\sSEK", mail().text)
    assert not re.search(r"12\s500,00", mail().text)

  def test_shows_what_the_invoice_asked_for_and_what_came_in_after_a_part_payment(self) -> None:
    part = mail(amount=12500)
    assert re.search(r"- 2\s500,00\sSEK$", part.subject)
    assert re.search(r"Fakturabelopp: 12\s500,00\sSEK\nBetalt: 10\s000,00\sSEK\nAtt betala: 2\s500,00\sSEK", part.text)
    assert "Betalt:" not in mail().text

  def test_names_a_rot_rut_invoices_amount_as_the_customers_share(self) -> None:
    rot = {**INVOICE, "deduction_total": 5000}
    sv = mail(invoice=rot, amount=7500)
    assert re.search(r"Ditt belopp enligt fakturan: 7\s500,00\sSEK\nBetalt: 5\s000,00\sSEK", sv.text)
    assert "Fakturabelopp:" not in sv.text
    assert re.search(r"Your amount on the invoice: 7,500\.00\sSEK", mail(invoice=rot, amount=7500, customer=ENGLISH).text)


class TestPayBy:
  def test_asks_for_payment_by_a_date_in_the_final_reminder(self) -> None:
    assert "ber dig betala senast den 2027-01-24." in mail(level=3).text
    assert "ask you to pay by 2027-01-24." in mail(level=3, customer=ENGLISH).text

  def test_carries_the_pay_by_date_as_a_row_of_its_own_whatever_its_text_says(self) -> None:
    final = mail(level=3, company={**COMPANY, "reminder_text_overrides": {"level_3": {"body": "Betala omgående, tack."}}})
    assert "senast den" not in final.text
    assert "Förfallodatum: 2026-12-02\nBetala senast: 2027-01-24\n" in final.text
    assert "Betala senast:" in final.html
    assert "Pay by: 2027-01-24\n" in mail(level=3, customer=ENGLISH).text
    for level in (1, 2):
      assert "Betala senast:" not in mail(level=level).text


def test_shows_the_invoices_payment_link_until_a_payment_comes_in() -> None:
  linked = {**INVOICE, "payment_link_url": "https://pay.example.se/l/abc"}
  assert re.search(r'<a href="https://pay\.example\.se/l/abc"[^>]*>Betala online</a>', mail(invoice=linked).html)
  assert "Betalningsinformation:\nBetala online: https://pay.example.se/l/abc\n" in mail(invoice=linked).text
  assert "Pay online: https://pay.example.se/l/abc" in mail(invoice=linked, customer=ENGLISH).text
  # A link for the full amount would ask too much after a part payment.
  part = mail(invoice=linked, amount=12500)
  assert "pay.example.se" not in part.html + part.text
  # Bankgirot debits an Autogiro invoice: no button to pay it by hand.
  assert "pay.example.se" not in mail(invoice={**linked, "autogiro_payer_number": "1234567"}).html
  assert "Betala online" not in mail().text


class TestWording:
  def test_words_each_level_and_level_3_is_a_final_reminder_with_no_inkasso_threat(self) -> None:
    assert mail(level=2).subject.startswith("Andra påminnelsen: Faktura F-1042")
    final = mail(level=3)
    assert final.subject.startswith("Slutlig påminnelse: Faktura F-1042")
    assert "inkasso" not in (final.text + final.html).lower()

  def test_never_mentions_a_fee_or_interest(self) -> None:
    for level in (1, 2, 3):
      assert not re.search(r"påminnelseavgift|dröjsmålsränta|ränta", mail(level=level).text, re.IGNORECASE)

  def test_shows_the_invoice_payment_rows_the_answer_link_and_the_reply_line(self) -> None:
    assert "Betalningsinformation:" in mail().text
    assert "123-4567" in mail().text
    assert 'href="https://app.fortknox.example/invoice-action/tok123"' in mail().html
    assert "Svara direkt på det här mejlet." in mail().text

  def test_leaves_out_the_answer_link_and_the_reply_line_when_there_is_none(self) -> None:
    bare = mail(action_url=None, reply_to=None)
    assert "invoice-action" not in bare.html
    assert "Svara direkt" not in bare.text

  def test_writes_english_to_an_english_speaking_customer(self) -> None:
    english = mail(customer=ENGLISH)
    assert re.fullmatch(r"Friendly reminder: Invoice F-1042 - 2,500\.00\sSEK", english.subject)
    assert '<html lang="en">' in english.html

  def test_uses_the_companys_own_swedish_text_per_level_with_placeholders_escaped(self) -> None:
    own = {"level_1": {"subject": "Påminnelse {fakturanummer}", "body": "Hej <b>{kundnamn}</b>, {dagar} dagar sedan."}}
    company = {**COMPANY, "reminder_text_overrides": own}
    assert mail(company=company).subject == "Påminnelse F-1042"
    assert "Hej &lt;b&gt;Kund AB&lt;/b&gt;, 15 dagar sedan." in mail(company=company).html
    # Level 2 and the English mail keep the stock text.
    assert mail(company=company, level=2).subject.startswith("Andra påminnelsen")
    assert mail(company=company, customer=ENGLISH).subject.startswith("Friendly reminder")

  def test_escapes_a_customer_name_and_keeps_the_subject_on_one_line(self) -> None:
    company = {**COMPANY, "reminder_text_overrides": {"level_1": {"subject": "Rad ett\nRad två {kundnamn}"}}}
    hostile = mail(company=company, customer={"name": "<script>x</script>"})
    assert hostile.subject == "Rad ett Rad två <script>x</script>"
    assert "<script>" not in hostile.html

  def test_has_a_stock_text_for_every_level_in_both_languages(self) -> None:
    for texts in REMINDER_EMAIL_DEFAULT_TEXTS.values():
      assert sorted(texts) == [1, 2, 3]
      for stock in texts.values():
        assert "{fakturanummer}" in stock.subject
        assert "{förfallodatum}" in stock.body


class TestSate:
  """An aktiebolag's letters state its säte (ABL 28 kap. 5 §), as the invoice mail does."""

  def test_prints_the_sellers_sate_in_the_footer_when_set(self) -> None:
    company = {**COMPANY, "registered_office": "Stockholm", "vat_number": "SE556677889901", "f_skatt": True}
    assert "Org.nr: 5566778899 | Säte: Stockholm | VAT: SE556677889901 | Innehar F-skattsedel" in mail(company=company).text
    assert "Org.nr: 5566778899 | Säte: Stockholm" in mail(company=company).html
    english = mail(company={**company, "registered_office": "Malmö <b>"}, customer=ENGLISH)
    assert "Reg. no.: 5566778899 | Registered office: Malmö &lt;b&gt;" in english.html
    assert "Malmö <b>" not in english.html

  def test_prints_no_sate_when_none_is_set_nor_for_an_enskild_firma(self) -> None:
    none = mail(company={**COMPANY, "registered_office": None, "vat_number": None, "f_skatt": False})
    assert "Org.nr: 5566778899\n" in none.text
    assert "Säte" not in none.text
    sole = {"entity_type": "enskild_firma", "org_number": "199001011234", "registered_office": "Stockholm"}
    assert "Säte" not in mail(company={**COMPANY, **sole}).text
