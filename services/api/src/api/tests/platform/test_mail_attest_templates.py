"""The attest mail templates; port of src/lib/email/__tests__/attest-batch-templates.test.ts (the batched mail and
the registrant notice), attest-decision-templates.test.ts and attest-request-templates.test.ts."""

import dataclasses
import re
from decimal import Decimal
from typing import Any

from api.mailer.attest_batch_templates import (
  AttestBatchEmailData,
  AttestBatchEmailInvoice,
  generate_attest_batch_email_html,
  generate_attest_batch_email_subject,
  generate_attest_batch_email_text,
)
from api.mailer.attest_decision_templates import (
  AttestDecisionEmailData,
  AttestDecisionEmailInvoice,
  generate_attest_decision_email_html,
  generate_attest_decision_email_subject,
  generate_attest_decision_email_text,
)
from api.mailer.attest_notice_templates import (
  AttestNoticeEmailData,
  AttestNoticeEmailInvoice,
  generate_attest_notice_email_html,
  generate_attest_notice_email_subject,
  generate_attest_notice_email_text,
)
from api.mailer.attest_request_templates import (
  AttestRequestEmailData,
  generate_attest_request_email_html,
  generate_attest_request_email_subject,
  generate_attest_request_email_text,
)

DASHES = re.compile("[–—]")


def invoice(supplier_name: str, total: int, due_date: str = "2026-11-05") -> AttestBatchEmailInvoice:
  return AttestBatchEmailInvoice(supplier_name=supplier_name, invoice_number="4816", arrival_number=7, total=Decimal(total), currency="SEK", due_date=due_date)


def notice_invoice(supplier_name: str, total: int, due_date: str = "2026-11-05") -> AttestNoticeEmailInvoice:
  return AttestNoticeEmailInvoice(**dataclasses.asdict(invoice(supplier_name, total, due_date)))


def batch(**overrides: Any) -> AttestBatchEmailData:
  base: dict[str, Any] = {
    "kind": "request",
    "company_name": "Kundbolaget AB",
    "invoices": [invoice("Möbelfirman AB", 29625), invoice("Konsultbolaget <AB>", 11250, "2026-11-19")],
    "registered_by": "Alex",
    "url": "https://byra.accounted.se/attest/lista/token",
    "app_name": "Byrån",
  }
  return AttestBatchEmailData(**{**base, **overrides})


class TestTheBatchedAttestMail:
  def test_names_one_invoice_by_supplier_and_amount_several_by_count_and_a_reminder_as_one(self) -> None:
    one = batch(invoices=[invoice("Möbelfirman AB", 29625)])
    assert re.fullmatch(r"Attestera Möbelfirman AB 29\s625\skr", generate_attest_batch_email_subject(one))
    assert generate_attest_batch_email_subject(batch()) == "2 leverantörsfakturor väntar på din attest"
    assert generate_attest_batch_email_subject(batch(kind="reminder")) == "Påminnelse: 2 leverantörsfakturor väntar på din attest"
    assert re.fullmatch(
      r"Påminnelse: attestera Möbelfirman AB .+, förfaller 2026-11-05", generate_attest_batch_email_subject(dataclasses.replace(one, kind="reminder"))
    )

  def test_lists_every_invoice_escapes_what_suppliers_write_and_offers_one_button_that_decides_nothing_by_itself(self) -> None:
    html = generate_attest_batch_email_html(batch())
    assert "Möbelfirman AB" in html
    assert "Konsultbolaget &lt;AB&gt;" in html
    assert "Konsultbolaget <AB>" not in html
    assert "Granska och attestera" in html
    assert 'href="https://byra.accounted.se/attest/lista/token"' in html
    assert not re.search(r"beslut=", html)
    assert "BYRÅN" in html
    text = generate_attest_batch_email_text(batch())
    assert "2 leverantörsfakturor till Kundbolaget AB väntar på din attest. Alex har registrerat dem." in text
    assert "Granska och attestera: https://byra.accounted.se/attest/lista/token" in text
    assert not DASHES.search(f"{html}{text}")


def notice(**overrides: Any) -> AttestNoticeEmailData:
  base: dict[str, Any] = {
    "kind": "overdue",
    "company_name": "Kundbolaget AB",
    "invoices": [notice_invoice("Möbelfirman AB", 29625, "2026-09-15"), notice_invoice("Möbelfirman AB", 24375, "2026-09-15")],
    "url": "https://byra.accounted.se/supplier-invoices?tab=registered",
    "reason": "registrant",
    "app_name": "Byrån",
  }
  return AttestNoticeEmailData(**{**base, **overrides})


class TestTheRegistrantNotice:
  def test_says_the_due_date_passed_without_attest_or_that_nobody_can_attest_and_what_to_do(self) -> None:
    assert generate_attest_notice_email_subject(notice()) == "2 leverantörsfakturor har passerat förfallodagen utan attest"
    assert generate_attest_notice_email_subject(notice(kind="blocked", invoices=[notice_invoice("Möbelfirman AB", 29625)])).startswith(
      "Ingen kan attestera Möbelfirman AB "
    )
    blocked = generate_attest_notice_email_text(notice(kind="blocked", url="https://byra.accounted.se/settings/attest"))
    assert "Den som registrerar får också attestera" in blocked
    assert "Öppna attestreglerna: https://byra.accounted.se/settings/attest" in blocked
    html = generate_attest_notice_email_html(notice(reason="fallback"))
    assert "ägare eller administratör" in html
    assert "Öppna leverantörsfakturorna" in html
    assert not DASHES.search(f"{html}{blocked}")


def inv(**overrides: Any) -> AttestDecisionEmailInvoice:
  base: dict[str, Any] = {
    "supplier_name": "Möbelfirman AB",
    "invoice_number": "F-100",
    "arrival_number": 7,
    "total": Decimal(29625),
    "currency": "SEK",
    "due_date": "2026-09-15",
    "decision": "approved",
    "comment": None,
  }
  return AttestDecisionEmailInvoice(**{**base, **overrides})


def decision_data(invoices: list[AttestDecisionEmailInvoice]) -> AttestDecisionEmailData:
  return AttestDecisionEmailData(
    company_name="Kundbolaget AB",
    attester_name="Kim",
    invoices=invoices,
    list_url="https://byra.accounted.se/supplier-invoices?tab=to_pay",
    reason="registrant",
    app_name="Byrån",
  )


class TestAttestDecisionMail:
  def test_names_one_invoice_by_supplier_and_amount_several_by_count_a_mixed_answer_as_an_answer(self) -> None:
    assert re.fullmatch(r"Kim godkände Möbelfirman AB 29\s625(,00)?\skr", generate_attest_decision_email_subject(decision_data([inv()])))
    assert generate_attest_decision_email_subject(decision_data([inv(decision="rejected")])).startswith("Kim nekade Möbelfirman AB")
    assert generate_attest_decision_email_subject(decision_data([inv(), inv()])) == "Kim godkände 2 fakturor till Kundbolaget AB"
    assert (
      generate_attest_decision_email_subject(decision_data([inv(decision="rejected"), inv(decision="rejected")])) == "Kim nekade 2 fakturor till Kundbolaget AB"
    )
    assert generate_attest_decision_email_subject(decision_data([inv(), inv(decision="rejected")])) == "Kim har svarat på 2 fakturor till Kundbolaget AB"

  def test_lists_the_attested_ones_as_ready_to_pay_and_the_rejected_ones_with_the_comment_escaped(self) -> None:
    mail = decision_data([inv(), inv(supplier_name="Konsult <AB>", invoice_number=None, decision="rejected", comment="Fel belopp & datum")])
    html = generate_attest_decision_email_html(mail)
    assert "Redo att betala" in html
    assert "Nekade" in html
    assert "Konsult &lt;AB&gt;, ankomstnummer 7" in html
    assert "Kommentar: Fel belopp &amp; datum" in html
    assert 'href="https://byra.accounted.se/supplier-invoices?tab=to_pay"' in html
    assert "BYRÅN" in html
    text = generate_attest_decision_email_text(mail)
    assert "- Möbelfirman AB, faktura F-100" in text
    assert "  Kommentar: Fel belopp & datum" in text
    assert "Du får mejlet för att du registrerade fakturorna i Kundbolaget AB." in text

  def test_says_why_a_fallback_recipient_gets_it(self) -> None:
    text = generate_attest_decision_email_text(dataclasses.replace(decision_data([inv()]), reason="fallback"))
    assert "ägare eller administratör i Kundbolaget AB" in text


REQUEST = AttestRequestEmailData(
  company_name="Testbolaget AB",
  supplier_name="Kontor & Co <AB>",
  invoice_number="F-1",
  arrival_number=7,
  total=Decimal(12500),
  currency="SEK",
  due_date="2026-10-31",
  registered_by="Cilla",
  approve_url="https://app.example.se/attest/tok?beslut=godkann",
  reject_url="https://app.example.se/attest/tok?beslut=neka",
  expires_at="2026-10-21T09:00:00Z",
  app_name="Accounted",
)


class TestAttestRequestMail:
  def test_names_the_supplier_and_the_amount_in_the_subject(self) -> None:
    assert re.fullmatch(r"Attestera Kontor & Co <AB> 12\s500\skr", generate_attest_request_email_subject(REQUEST))

  def test_carries_both_buttons_escapes_the_supplier_and_says_the_link_works_without_a_login(self) -> None:
    html = generate_attest_request_email_html(REQUEST)
    assert 'href="https://app.example.se/attest/tok?beslut=godkann"' in html
    assert 'href="https://app.example.se/attest/tok?beslut=neka"' in html
    assert "Kontor &amp; Co &lt;AB&gt;" in html
    assert "<AB>" not in html
    assert "Du behöver inte logga in" in html

  def test_has_both_links_in_the_text_part_and_the_ankomstnummer_when_the_invoice_has_no_number(self) -> None:
    text = generate_attest_request_email_text(dataclasses.replace(REQUEST, invoice_number=None))
    assert "Godkänn: https://app.example.se/attest/tok?beslut=godkann" in text
    assert "Neka: https://app.example.se/attest/tok?beslut=neka" in text
    assert "ankomstnummer 7" in text
