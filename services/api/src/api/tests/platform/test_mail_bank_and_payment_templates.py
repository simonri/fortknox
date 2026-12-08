"""The bank and payment mail templates; port of src/lib/email/__tests__/bank-connect-invite-templates.test.ts,
bank-switch-templates.test.ts, payment-failed-templates.test.ts, payment-signing-request-templates.test.ts and
peppol-plan-required-templates.test.ts."""

import dataclasses
import re
from decimal import Decimal

import pytest
from api.companies.service import BrandingConfig
from api.mailer.bank_connect_invite_templates import (
  BankConnectInviteEmailData,
  generate_bank_connect_invite_email_html,
  generate_bank_connect_invite_email_subject,
  generate_bank_connect_invite_email_text,
)
from api.mailer.bank_switch_templates import (
  BankSwitchEmailData,
  generate_bank_switch_email_html,
  generate_bank_switch_email_subject,
  generate_bank_switch_email_text,
  join_bank_names,
)
from api.mailer.payment_failed_templates import (
  PaymentFailedEmailData,
  PaymentFailedEmailLine,
  generate_payment_failed_email_html,
  generate_payment_failed_email_subject,
  generate_payment_failed_email_text,
)
from api.mailer.payment_signing_request_templates import (
  PaymentSigningRequestEmailData,
  generate_payment_signing_request_email_html,
  generate_payment_signing_request_email_subject,
  generate_payment_signing_request_email_text,
)
from api.mailer.peppol_plan_required_templates import (
  PeppolPlanRequiredEmailData,
  generate_peppol_plan_required_email_html,
  generate_peppol_plan_required_email_subject,
  generate_peppol_plan_required_email_text,
)
from api.transactions.payments import signing_link_expiry

DASHES = re.compile("[–—]")

CONNECT = BankConnectInviteEmailData(
  company_name="Bolaget & Co AB",
  requester="Byrån AB",
  bank_name="Swedbank",
  invite_url="https://app.accounted.se/koppla/abc",
  offer_payments=True,
  app_name="Accounted",
)


class TestBankConnectInviteMail:
  def test_says_who_asks_which_company_and_bank_what_to_have_ready_the_link_and_the_7_days(self) -> None:
    assert generate_bank_connect_invite_email_subject(CONNECT) == "Koppla banken för Bolaget & Co AB med BankID"
    text = generate_bank_connect_invite_email_text(CONNECT)
    assert "Byrån AB ber dig som firmatecknare" in text
    assert "Bolaget & Co ABs bankkonto hos Swedbank till Accounted" in text
    assert "BankID, och behörighet till företagets konton hos banken" in text
    assert "verifiera företaget för betalningar" in text
    assert "Koppla banken: https://app.accounted.se/koppla/abc" in text
    assert "giltig i 7 dagar" in text
    assert "Open Payments Europe AB" in text

  def test_escapes_names_in_the_html_and_shows_the_url_in_clear_text_beside_the_button(self) -> None:
    html = generate_bank_connect_invite_email_html(CONNECT)
    assert "Bolaget &amp; Co AB" in html
    assert "Bolaget & Co AB" not in html
    assert 'href="https://app.accounted.se/koppla/abc"' in html
    assert "Länken går till:" in html
    assert "hos Swedbank" in html

  def test_leaves_the_bank_and_the_payments_offer_out_when_the_link_has_neither(self) -> None:
    plain = dataclasses.replace(CONNECT, bank_name=None, offer_payments=False)
    text = generate_bank_connect_invite_email_text(plain)
    assert "Bolaget & Co ABs bankkonto till Accounted" in text
    assert "hos Swedbank" not in text
    assert "välj bank, signera med BankID" in text
    assert "betalningar" not in text
    assert "betalningar" not in generate_bank_connect_invite_email_html(plain)

  def test_never_uses_an_em_or_en_dash(self) -> None:
    for out in [
      generate_bank_connect_invite_email_subject(CONNECT),
      generate_bank_connect_invite_email_text(CONNECT),
      generate_bank_connect_invite_email_html(CONNECT),
    ]:
      assert not DASHES.search(out)


ANNOUNCEMENT = BankSwitchEmailData(
  kind="announcement",
  bank_names=["Swedbank"],
  deadline="2026-11-09",
  days_left=28,
  switch_url="https://app.gnubok.se/settings/connections?bank_connect_switch=11111111-1111-4111-8111-111111111111",
  company_name="Exempelbolaget AB",
  byra_managed=False,
)
REMINDER = dataclasses.replace(ANNOUNCEMENT, kind="reminder", days_left=3)
STOPPED = dataclasses.replace(ANNOUNCEMENT, kind="reminder", days_left=-1)


class TestJoinBankNames:
  def test_reads_as_swedish(self) -> None:
    assert join_bank_names(["Swedbank"]) == "Swedbank"
    assert join_bank_names(["Swedbank", "SEB"]) == "Swedbank och SEB"
    assert join_bank_names(["Swedbank", "SEB", "Nordea"]) == "Swedbank, SEB och Nordea"
    assert join_bank_names([" ", ""]) == "banken"


@pytest.mark.usefixtures("accounted_branding")
class TestBankSwitchEmailTemplates:
  def test_announces_the_switch_with_the_deadline_the_button_to_the_deep_link_and_the_history_line(self) -> None:
    subject = generate_bank_switch_email_subject(ANNOUNCEMENT)
    html = generate_bank_switch_email_html(ANNOUNCEMENT)
    text = generate_bank_switch_email_text(ANNOUNCEMENT)
    assert subject == "Bankkopplingen till Swedbank byter leverantör - Exempelbolaget AB"
    assert "9 nov. 2026" in html
    assert f'href="{ANNOUNCEMENT.switch_url}"' in html
    assert "Byt bankkoppling" in html
    assert "Historiken behålls" in html
    assert f"Knappen leder till {ANNOUNCEMENT.switch_url}." in html
    assert f"Byt bankkoppling: {ANNOUNCEMENT.switch_url}" in text
    assert "Senast: 9 nov. 2026" in text
    assert "Historiken behålls" in text
    assert "inte av byrån" not in html

  def test_reminds_with_the_days_left_and_after_the_deadline_says_the_feed_has_stopped(self) -> None:
    assert generate_bank_switch_email_subject(REMINDER) == "Påminnelse: byt bankkopplingen till Swedbank senast 9 nov. 2026 - Exempelbolaget AB"
    assert "Det är 3 dagar kvar" in generate_bank_switch_email_text(REMINDER)
    assert "Påminnelse" in generate_bank_switch_email_subject(dataclasses.replace(REMINDER, days_left=1))
    assert "i dag är sista dagen" in generate_bank_switch_email_text(dataclasses.replace(REMINDER, days_left=0))
    assert generate_bank_switch_email_subject(STOPPED) == "Hämtningen från Swedbank har stoppats - Exempelbolaget AB"
    assert "hämtas ikapp" in generate_bank_switch_email_text(STOPPED)

  def test_says_on_the_day_the_feed_stops_that_from_today_the_old_connection_fetches_nothing_and_still_points_at_the_switch(self) -> None:
    sunset = dataclasses.replace(ANNOUNCEMENT, kind="sunset", days_left=-1)
    assert generate_bank_switch_email_subject(sunset) == "Från i dag hämtar den gamla kopplingen inga transaktioner - Exempelbolaget AB"
    text = generate_bank_switch_email_text(sunset)
    assert "Den tidigare leverantören av bankkopplingen till Swedbank har stängts" in text
    assert "hämtas ikapp" in text
    assert f"Byt bankkoppling: {ANNOUNCEMENT.switch_url}" in text
    assert "Historiken behålls" in generate_bank_switch_email_html(sunset)

  def test_tells_a_byra_managed_company_that_its_own_bankid_signs_the_switch(self) -> None:
    data = dataclasses.replace(ANNOUNCEMENT, byra_managed=True)
    assert "inte av byrån" in generate_bank_switch_email_html(data)
    assert "inte av byrån" in generate_bank_switch_email_text(data)

  def test_names_every_bank_and_the_plural_button_when_several_wait(self) -> None:
    data = dataclasses.replace(ANNOUNCEMENT, bank_names=["Swedbank", "SEB"], switch_url="https://app.gnubok.se/settings/connections")
    assert generate_bank_switch_email_subject(data) == "Bankkopplingarna till Swedbank och SEB byter leverantör - Exempelbolaget AB"
    assert "Byt bankkopplingarna" in generate_bank_switch_email_html(data)
    assert "per bank" in generate_bank_switch_email_text(data)

  def test_signs_off_as_the_app_escapes_user_text_and_uses_no_alarm_colors(self, accounted_branding: BrandingConfig) -> None:
    data = dataclasses.replace(ANNOUNCEMENT, company_name="Fisk & <Co> AB", bank_names=["Swed<bank>"])
    html = generate_bank_switch_email_html(data)
    assert f"<strong>{accounted_branding.app_name}</strong>" in html
    assert "Fisk &amp; &lt;Co&gt; AB" in html
    assert "Swed&lt;bank&gt;" in html
    assert "<Co>" not in html
    assert not re.search(r"#dc2626|#ea580c|#ef4444|#b91c1c", html, re.IGNORECASE)

  def test_tells_a_company_whose_bank_the_new_provider_does_not_reach_when_its_feed_ends_and_how_the_file_import_goes_on(self) -> None:
    uncovered = dataclasses.replace(
      ANNOUNCEMENT, kind="uncovered", bank_names=["Wise"], days_left=5, switch_url="https://app.gnubok.se/import?mode=bank", byra_managed=True
    )
    subject = generate_bank_switch_email_subject(uncovered)
    html = generate_bank_switch_email_html(uncovered)
    text = generate_bank_switch_email_text(uncovered)
    assert subject == "Kopplingen till Wise slutar hämta transaktioner 9 nov. 2026 - Exempelbolaget AB"
    assert "den nya leverantören når inte banken än. Efter 9 nov. 2026 hämtas inga nya transaktioner därifrån." in text
    assert "ladda ner kontoutdraget från Wise som fil (CSV eller camt) och importera det under Importera, Bankfil." in text
    assert "Hämtas till: 9 nov. 2026" in text
    assert "Importera bankfil: https://app.gnubok.se/import?mode=bank" in text
    assert 'href="https://app.gnubok.se/import?mode=bank"' in html
    assert "Hämtas till" in html
    # Nothing to switch and no BankID to sign: no switch wording, no byrå line.
    assert not re.search(r"Byt till ny koppling|BankID", text)

  def test_adds_the_banks_the_new_provider_does_not_reach_to_a_switch_mail_as_the_file_import_after_the_deadline(self) -> None:
    text = generate_bank_switch_email_text(dataclasses.replace(ANNOUNCEMENT, uncovered_bank_names=["PayPal", "Wise"]))
    assert "PayPal och Wise nås inte av den nya leverantören: efter 9 nov. 2026 importerar du kontoutdrag därifrån som fil under Importera, Bankfil." in text
    assert "PayPal nås inte av den nya leverantören: importera kontoutdrag därifrån som fil under Importera, Bankfil." in generate_bank_switch_email_text(
      dataclasses.replace(STOPPED, uncovered_bank_names=["PayPal"])
    )
    assert not re.search(r"nås inte", generate_bank_switch_email_text(ANNOUNCEMENT))

  def test_leaves_the_company_row_out_when_the_name_is_unknown(self) -> None:
    data = dataclasses.replace(ANNOUNCEMENT, company_name="")
    assert "Företag" not in generate_bank_switch_email_html(data)
    assert generate_bank_switch_email_subject(data) == "Bankkopplingen till Swedbank byter leverantör"


DEROME = PaymentFailedEmailLine(
  payee="Derome Bygg AB",
  invoice_label="faktura 1042",
  amount=Decimal("12500.5"),
  currency="SEK",
  execution_date="2026-10-20",
  reason="Användaren saknar behörighet att betala från kontot. Ändra behörigheterna i internetbanken.",
)
FAILED = PaymentFailedEmailData(company_name="Bygg & Co AB", payments=[DEROME], payments_url="https://app.accounted.se/payments", app_name="Accounted")


class TestPaymentFailedMail:
  def test_names_the_payee_what_it_was_the_bank_reason_what_to_do_and_the_way_to_betalningar(self) -> None:
    assert generate_payment_failed_email_subject(FAILED) == "Betalningen till Derome Bygg AB gick inte igenom"
    text = generate_payment_failed_email_text(FAILED)
    assert "Banken har inte genomfört den här betalningen från Bygg & Co AB, så mottagaren har inte fått pengarna." in text
    assert re.search(r"- Derome Bygg AB, 12\s500,50\s*kr, faktura 1042, betalningsdag 2026-10-20", text)
    assert DEROME.reason in text
    assert "Åtgärda orsaken och gör en ny betalning, i Accounted eller i internetbanken." in text
    assert "Öppna Betalningar: https://app.accounted.se/payments" in text
    assert "för att du skapade, godkände eller signerade betalningen" in text

  def test_speaks_of_several_payments_in_the_plural_with_the_company_in_the_subject(self) -> None:
    several = dataclasses.replace(FAILED, payments=[DEROME, dataclasses.replace(DEROME, payee="Skatteverket", invoice_label=None, amount=Decimal(800))])
    assert generate_payment_failed_email_subject(several) == "2 betalningar från Bygg & Co AB gick inte igenom"
    text = generate_payment_failed_email_text(several)
    assert "de här betalningarna från Bygg & Co AB, så mottagarna har inte fått pengarna" in text
    assert re.search(r"- Skatteverket, 800\s*kr, betalningsdag 2026-10-20", text)

  def test_escapes_names_in_the_html_keeps_the_subject_on_one_line_and_shows_the_url_beside_the_button(self) -> None:
    hostile = dataclasses.replace(FAILED, company_name="A<b>\nB", payments=[dataclasses.replace(DEROME, payee="<script>x</script>")])
    html = generate_payment_failed_email_html(hostile)
    assert "<script>x</script>" not in html
    assert "&lt;script&gt;x&lt;/script&gt;" in html
    assert 'href="https://app.accounted.se/payments"' in html
    assert 'Länken går till: <a href="https://app.accounted.se/payments"' in html
    assert generate_payment_failed_email_subject(dataclasses.replace(hostile, payments=[DEROME, DEROME])) == "2 betalningar från A<b> B gick inte igenom"


SIGNING = PaymentSigningRequestEmailData(
  company_name="Bolaget & Co AB",
  requester="Byrån AB",
  order_count=3,
  total_amount=Decimal("12500.5"),
  currency="SEK",
  signing_url="https://app.accounted.se/betala/abc",
  expires_at="2026-10-17T12:05:00.000Z",
  note="Leverantörerna för oktober <3",
  app_name="Accounted",
)

# What Accounted's formatSigningLinkExpiry prints for the instants below (banking.api.15 ports it; until then the stub
# stands in with these, recorded in tests/parity/platform/mail_templates_api09.expected.json.gz).
_EXPIRY = {"2026-10-17T12:05:00.000Z": "17 oktober 2026 kl. 14:05"}


@pytest.fixture
def expiry_stand_in(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(signing_link_expiry, "format_signing_link_expiry", lambda iso: _EXPIRY[iso])


@pytest.mark.usefixtures("expiry_stand_in")
class TestPaymentSigningRequestMail:
  def test_says_who_asks_which_company_how_many_payments_and_how_much_the_link_and_when_it_runs_out(self) -> None:
    assert generate_payment_signing_request_email_subject(SIGNING) == "Signera 3 betalningar från Bolaget & Co AB med BankID"
    text = generate_payment_signing_request_email_text(SIGNING)
    assert "Byrån AB har förberett 3 betalningar från Bolaget & Co AB på totalt" in text
    assert re.search(r"12\s500,50\s*kr", text)
    assert "ber dig som firmatecknare att signera med BankID" in text
    assert "Leverantörerna för oktober <3" in text
    assert "Granska och signera: https://app.accounted.se/betala/abc" in text
    assert "Inget betalas förrän du har signerat" in text
    assert "gäller till 17 oktober 2026 kl. 14:05" in text
    assert "Open Payments Europe AB" in text

  def test_speaks_of_one_payment_in_the_singular(self) -> None:
    one = dataclasses.replace(SIGNING, order_count=1)
    assert generate_payment_signing_request_email_subject(one) == "Signera en betalning från Bolaget & Co AB med BankID"
    assert "har förberett en betalning från" in generate_payment_signing_request_email_text(one)

  def test_escapes_names_and_the_note_in_the_html_and_shows_the_url_in_clear_text_beside_the_button(self) -> None:
    html = generate_payment_signing_request_email_html(SIGNING)
    assert "Bolaget &amp; Co AB" in html
    assert "Bolaget & Co AB" not in html
    assert "Leverantörerna för oktober &lt;3" in html
    assert 'href="https://app.accounted.se/betala/abc"' in html
    assert "Länken går till:" in html

  def test_leaves_the_note_out_when_there_is_none(self) -> None:
    plain = dataclasses.replace(SIGNING, note=None)
    assert "oktober <3" not in generate_payment_signing_request_email_text(plain)
    assert "border-left" not in generate_payment_signing_request_email_html(plain)

  def test_never_uses_an_em_or_en_dash(self) -> None:
    for out in [
      generate_payment_signing_request_email_subject(SIGNING),
      generate_payment_signing_request_email_text(SIGNING),
      generate_payment_signing_request_email_html(SIGNING),
    ]:
      assert not DASHES.search(out)


class TestFormatSigningLinkExpiry:
  @pytest.mark.needs_stub("api.transactions.payments.signing_link_expiry.format_signing_link_expiry")
  def test_tells_the_expiry_in_stockholm_time(self) -> None:
    assert signing_link_expiry.format_signing_link_expiry("2026-01-10T07:30:00.000Z") == "10 januari 2026 kl. 08:30"


PEPPOL = PeppolPlanRequiredEmailData(company_name="Kund AB", billing_url="https://app.example.test/settings/billing", app_name="Accounted")


class TestPeppolPlanRequiredMail:
  def test_says_what_was_asked_why_it_is_not_on_and_where_to_choose_a_plan(self) -> None:
    assert generate_peppol_plan_required_email_subject() == "Peppol kräver ett betalt abonnemang"
    text = generate_peppol_plan_required_email_text(PEPPOL)
    assert "Vi har tagit emot begäran om Peppol för Kund AB." in text
    assert "Kund AB har inget betalt abonnemang just nu" in text
    assert "slås Peppol på automatiskt" in text
    assert "Välj abonnemang: https://app.example.test/settings/billing" in text
    assert "Du får det här mejlet för att du begärde Peppol i Accounted." in text
    assert 'href="https://app.example.test/settings/billing"' in generate_peppol_plan_required_email_html(PEPPOL)

  def test_escapes_the_company_name_in_the_html(self) -> None:
    html = generate_peppol_plan_required_email_html(dataclasses.replace(PEPPOL, company_name="<b>A & B</b>"))
    assert "<b>A" not in html
    assert "&lt;b&gt;A &amp; B&lt;/b&gt;" in html
