"""Port of src/lib/email/__tests__/brand-mail-snapshots.test.ts: the WL-13 brand-mail suite. For every template class
(invite, payslip, invoice, reminder) the three sender states:

  - branded company   -> brand sender + brand-domain links + no platform ("Accounted") leakage in the body
  - unbranded company -> the platform output, unchanged
  - unverified sender domain -> platform-address fallback (from_name set, no from_address)

toMatchSnapshot() compares against the vitest snapshots, copied verbatim into snapshots/brand_mail.json.
"""

import json
import re
from pathlib import Path
from typing import Any

import pytest
from api.mailer.brand_sender import BrandSender, get_base_url_for_brand, get_sender_for_company
from api.mailer.invite_templates import InviteEmailData, generate_invite_email_html, generate_invite_email_subject, generate_invite_email_text
from api.mailer.invoice_templates import InvoiceEmailData, generate_invoice_email_html
from api.mailer.reminder_templates import ReminderEmailData, generate_reminder_email_html, generate_reminder_email_text
from api.salary.service import build_payslip_link_email
from api.tests.fixtures.accounted_rows import make_company_settings, make_customer, make_invoice
from api.tests.platform.mail_fakes import BrandResolver, make_brand

SNAPSHOTS = json.loads((Path(__file__).parent / "snapshots" / "brand_mail.json").read_text())

VERIFIED = make_brand()
UNVERIFIED = make_brand(sender_domain_status="pending")

pytestmark = pytest.mark.usefixtures("accounted_branding")


@pytest.fixture
def brand(brand_for_company: BrandResolver) -> BrandResolver:
  brand_for_company.result = None
  return brand_for_company


def _accounted(text: str) -> bool:
  return re.search("accounted", text, re.IGNORECASE) is not None


class TestInviteMail:
  async def _compose(self) -> dict[str, Any]:
    sender = await get_sender_for_company("company-1")
    base_url = get_base_url_for_brand(sender.brand)
    data = InviteEmailData(
      company_name="Kund AB",
      inviter_email="sara@siffra.se",
      invite_url=f"{base_url}/invite/tok-1",
      app_name=sender.brand.app_name if sender.brand else None,
    )
    return {
      "sender": sender,
      "subject": generate_invite_email_subject(data),
      "html": generate_invite_email_html(data),
      "text": generate_invite_email_text(data),
    }

  @pytest.mark.asyncio
  async def test_branded_brand_sender_brand_domain_link_no_accounted_leakage(self, brand: BrandResolver) -> None:
    brand.result = VERIFIED
    mail = await self._compose()
    assert (mail["sender"].from_name, mail["sender"].from_address, mail["sender"].reply_to) == ("Siffra", "noreply@post.siffra.se", "support@siffra.se")
    assert "https://app.siffra.se/invite/tok-1" in mail["html"]
    assert "siffra" in mail["subject"]
    assert not _accounted(mail["html"])
    assert not _accounted(mail["text"])
    assert mail["html"] == SNAPSHOTS["invite mail (template class: invite) > branded: brand sender, brand-domain link, no Accounted leakage 1"]

  @pytest.mark.asyncio
  async def test_unbranded_byte_identical_to_the_un_overridden_template_on_the_canonical_url(self, brand: BrandResolver) -> None:
    mail = await self._compose()
    assert mail["sender"] == BrandSender(from_name=None, from_address=None, reply_to=None, brand=None)
    assert "https://app.gnubok.se/invite/tok-1" in mail["html"]
    todays = generate_invite_email_html(
      InviteEmailData(company_name="Kund AB", inviter_email="sara@siffra.se", invite_url="https://app.gnubok.se/invite/tok-1")
    )
    assert mail["html"] == todays
    assert mail["html"] == SNAPSHOTS["invite mail (template class: invite) > unbranded: byte-identical to the un-overridden template on the canonical URL 1"]

  @pytest.mark.asyncio
  async def test_unverified_sender_domain_via_accounted_fallback(self, brand: BrandResolver) -> None:
    brand.result = UNVERIFIED
    mail = await self._compose()
    assert mail["sender"].from_name == "Siffra"
    assert mail["sender"].from_address is None
    # Links and body still carry the brand even in the fallback.
    assert "https://app.siffra.se/invite/tok-1" in mail["html"]
    assert not _accounted(mail["html"])


class TestPayslipMail:
  async def _compose(self) -> tuple[BrandSender, Any]:
    sender = await get_sender_for_company("company-1")
    base_url = get_base_url_for_brand(sender.brand)
    mail = build_payslip_link_email(
      employee_first_name="Anna", company_name="Kund AB", period_year=2026, period_month=6, payment_date="2026-06-25", url=f"{base_url}/payslip/tok-1"
    )
    return sender, mail

  @pytest.mark.needs_stub("api.salary.service.build_payslip_link_email")
  @pytest.mark.asyncio
  async def test_branded_brand_sender_and_brand_domain_link(self, brand: BrandResolver) -> None:
    brand.result = VERIFIED
    sender, mail = await self._compose()
    assert (sender.from_name, sender.from_address) == ("Siffra", "noreply@post.siffra.se")
    assert "https://app.siffra.se/payslip/tok-1" in mail.html
    assert not _accounted(mail.html)
    assert mail.html == SNAPSHOTS["payslip mail (template class: payslip) > branded: brand sender and brand-domain link 1"]

  @pytest.mark.needs_stub("api.salary.service.build_payslip_link_email")
  @pytest.mark.asyncio
  async def test_unbranded_canonical_link_platform_sender_unchanged_body(self, brand: BrandResolver) -> None:
    sender, mail = await self._compose()
    assert sender.from_name is None
    assert sender.from_address is None
    assert "https://app.gnubok.se/payslip/tok-1" in mail.html
    assert mail.html == SNAPSHOTS["payslip mail (template class: payslip) > unbranded: canonical link, platform sender, unchanged body 1"]

  @pytest.mark.needs_stub("api.salary.service.build_payslip_link_email")
  @pytest.mark.asyncio
  async def test_unverified_sender_domain_via_accounted_fallback(self, brand: BrandResolver) -> None:
    brand.result = UNVERIFIED
    sender, _mail = await self._compose()
    assert sender.from_name == "Siffra"
    assert sender.from_address is None


def _invoice_data() -> InvoiceEmailData:
  return InvoiceEmailData(
    invoice=make_invoice(invoice_number="F-1001", invoice_date="2026-07-01", due_date="2026-07-31", total=1250, currency="SEK"),
    customer=make_customer(name="Erik Andersson", email="erik@example.se", language="sv"),
    company=make_company_settings(company_name="Kund AB", org_number="556000-0000"),
  )


class TestInvoiceMail:
  @pytest.mark.needs_stub("api.invoices.service.get_amount_to_pay")
  @pytest.mark.asyncio
  async def test_branded_mail_rides_the_brand_sender_domain_company_stays_the_display_sender(self, brand: BrandResolver) -> None:
    brand.result = VERIFIED
    sender = await get_sender_for_company("company-1")
    # The call site keeps from_name = company name and only picks up from_address from the brand.
    assert sender.from_address == "noreply@post.siffra.se"
    html = generate_invoice_email_html(_invoice_data())
    # Template content is company-branded and platform-free by design; the brand must not inject itself into the
    # customer-facing body.
    assert not _accounted(html)
    assert "Siffra" not in html
    assert "Kund AB" in html

  @pytest.mark.needs_stub("api.invoices.service.get_amount_to_pay")
  @pytest.mark.asyncio
  async def test_unbranded_template_output_unchanged_and_platform_free(self, brand: BrandResolver) -> None:
    sender = await get_sender_for_company("company-1")
    assert sender.from_address is None
    html = generate_invoice_email_html(_invoice_data())
    assert not _accounted(html)
    assert html == SNAPSHOTS["invoice mail (template class: invoice) > unbranded: template output unchanged and platform-free 1"]

  @pytest.mark.asyncio
  async def test_unverified_sender_domain_no_from_address_so_the_from_header_stays_byte_identical(self, brand: BrandResolver) -> None:
    brand.result = UNVERIFIED
    sender = await get_sender_for_company("company-1")
    assert sender.from_address is None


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


class TestReminderMail:
  @pytest.mark.needs_stub("api.invoices.service.get_amount_to_pay")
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

  @pytest.mark.needs_stub("api.invoices.service.get_amount_to_pay")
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
