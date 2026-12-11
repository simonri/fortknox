"""Port of src/lib/email/__tests__/consent-notification-templates.test.ts. The TS read the real getBranding(), whose
defaults are Accounted's; the tenancy stub is stood in for with those defaults (mail_fakes.ACCOUNTED_BRANDING)."""

import dataclasses
import re

import pytest
from api.companies import service as companies
from api.mailer.consent_notification_templates import (
  ConsentExpiryEmailData,
  generate_consent_expiry_email_html,
  generate_consent_expiry_email_subject,
  generate_consent_expiry_email_text,
)

pytestmark = pytest.mark.usefixtures("accounted_branding")

EXPIRED = ConsentExpiryEmailData(
  bank_name="SEB", days_until_expiry=0, renewal_url="https://app.gnubok.se/settings/banking", company_name="Exempelbolaget AB", is_expired=True
)
EXPIRING_SOON = dataclasses.replace(EXPIRED, days_until_expiry=3, is_expired=False)


class TestConsentExpiryEmailTemplates:
  def test_signs_off_as_the_app_never_as_the_recipient_company(self) -> None:
    html = generate_consent_expiry_email_html(EXPIRED)
    text = generate_consent_expiry_email_text(EXPIRED)
    app_name = companies.get_branding().app_name
    assert f"Med vänliga hälsningar,<br>\n          <strong>{app_name}</strong>" in html
    assert f"Med vänliga hälsningar,\n{app_name}" in text
    assert "Med vänliga hälsningar,<br>\n          <strong>Exempelbolaget" not in html

  def test_uses_no_alarm_colors_in_the_chrome(self) -> None:
    for data in (EXPIRED, EXPIRING_SOON):
      html = generate_consent_expiry_email_html(data)
      assert not re.search(r"#dc2626|#ea580c|#ef4444|#b91c1c", html, re.IGNORECASE)
      assert "Åtgärd krävs" not in html

  def test_names_the_bank_the_company_and_the_destination_url(self) -> None:
    html = generate_consent_expiry_email_html(EXPIRED)
    assert "SEB" in html
    assert "Exempelbolaget AB" in html
    # The URL is shown as plain text next to the button so the recipient can verify where it leads before clicking.
    assert len(html.split(EXPIRED.renewal_url)) - 1 >= 2

  def test_explains_why_the_recipient_got_the_email(self) -> None:
    html = generate_consent_expiry_email_html(EXPIRED)
    text = generate_consent_expiry_email_text(EXPIRED)
    support_email = companies.get_branding().support_email
    assert "Du får det här mejlet eftersom" in html
    assert support_email in html
    assert "Du får det här mejlet eftersom" in text
    assert support_email in text

  def test_omits_the_company_row_cleanly_when_no_company_name_is_available(self) -> None:
    data = dataclasses.replace(EXPIRED, company_name="")
    html = generate_consent_expiry_email_html(data)
    text = generate_consent_expiry_email_text(data)
    assert "Företag" not in html
    assert "för </" not in html
    assert "Företag:" not in text
    assert generate_consent_expiry_email_subject(data) == "Förnya bankkopplingen till SEB"

  def test_generates_calm_specific_subjects(self) -> None:
    assert generate_consent_expiry_email_subject(EXPIRED) == "Förnya bankkopplingen till SEB - Exempelbolaget AB"
    assert generate_consent_expiry_email_subject(EXPIRING_SOON) == "Bankkopplingen till SEB löper ut om 3 dagar - Exempelbolaget AB"
    assert (
      generate_consent_expiry_email_subject(dataclasses.replace(EXPIRING_SOON, days_until_expiry=1))
      == "Bankkopplingen till SEB löper ut om 1 dag - Exempelbolaget AB"
    )

  def test_pluralizes_days_in_the_expiring_soon_body(self) -> None:
    html = generate_consent_expiry_email_html(dataclasses.replace(EXPIRING_SOON, days_until_expiry=1))
    assert "löper ut om 1 dag" in html
    html3 = generate_consent_expiry_email_html(EXPIRING_SOON)
    assert "löper ut om 3 dagar" in html3
