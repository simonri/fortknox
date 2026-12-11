"""Ports of src/lib/email/__tests__/signing-request-templates.test.ts, signing-completed-templates.test.ts and
signing-mail-sender.test.ts.

The mails print through corporate's signing leaves (format_signing_moment, format_signing_short_moment,
company_initials, mail_logo), PortStubs until corporate.api.07: they are stood in with the answers the TS gives for
these inputs (needs_stub). format_signing_deadline is platform's own and runs for real.
"""

import re
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast

import pytest
from api.mailer import brand_sender
from api.mailer.brand_sender import BrandSender
from api.mailer.signing_completed_templates import (
  SigningCompletedEmailData,
  SigningCompletedSigner,
  generate_signing_completed_email_html,
  generate_signing_completed_email_subject,
  generate_signing_completed_email_text,
)
from api.mailer.signing_mail_sender import SigningFromIdentity, SigningMailIdentity, resolve_signing_mail_identity, signing_from_identity
from api.mailer.signing_request_templates import (
  SigningRequestEmailData,
  generate_signing_request_email_html,
  generate_signing_request_email_subject,
  generate_signing_request_email_text,
)
from api.signing import brand as signing_brand
from api.signing import format as signing_format
from api.signing import logo as signing_logo
from api.signing.brand import SigningSenderBrand
from api.signing.logo import MailLogo, SigningLogo

_MOMENTS = {"2026-10-17T12:05:00.000Z": "17 oktober 2026 kl. 14:05"}
_SHORT_MOMENTS = {"2026-10-17T11:00:00.000Z": "17 okt 2026, 13:00", "2026-10-17T12:05:00.000Z": "17 okt 2026, 14:05"}
_DASHES = re.compile("[–—]")


@pytest.fixture(autouse=True)
def signing_leaves(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(signing_format, "format_signing_moment", lambda iso: _MOMENTS[iso])
  monkeypatch.setattr(signing_format, "format_signing_short_moment", lambda iso: _SHORT_MOMENTS[iso])
  monkeypatch.setattr(signing_logo, "company_initials", lambda name: {"Bolaget & Co AB": "BC"}[name])


REQUEST = SigningRequestEmailData(
  company_name="Bolaget & Co AB",
  requester="Karin <Byrå> Andersson",
  title='Hyresavtal "Kontoret"',
  signing_url="https://app.accounted.se/signera/abc_DEF-123",
  expires_at="2026-10-17T12:05:00.000Z",
  message="Hej! Skriv under <3\nTack",
  page_count=3,
  signer_count=2,
  logo=MailLogo(src="https://storage.example.test/logos/c/logo-1.png", width=47, height=48),
  platform_name="Accounted",
)


class TestSigningRequestMail:
  def test_says_signera_and_the_title_in_the_subject_and_marks_a_reminder(self) -> None:
    assert generate_signing_request_email_subject(REQUEST) == 'Signera: Hyresavtal "Kontoret"'
    assert generate_signing_request_email_subject(replace(REQUEST, reminder=True)) == 'Signera: Hyresavtal "Kontoret" (påminnelse)'
    assert generate_signing_request_email_subject(replace(REQUEST, title="Två\r\nrader")) == "Signera: Två rader"

  def test_heads_with_who_asks_on_behalf_of_which_company_or_the_company_alone(self) -> None:
    assert "Karin &lt;Byrå&gt; Andersson på Bolaget &amp; Co AB ber dig signera ett dokument</h1>" in generate_signing_request_email_html(REQUEST)
    assert ">Bolaget &amp; Co AB ber dig signera ett dokument</h1>" in generate_signing_request_email_html(replace(REQUEST, requester=" bolaget & co ab "))
    assert "Karin &lt;Byrå&gt; Andersson på Bolaget &amp; Co AB väntar på din underskrift</h1>" in generate_signing_request_email_html(
      replace(REQUEST, reminder=True)
    )
    text = generate_signing_request_email_text(replace(REQUEST, requester="Bolaget & Co AB", reminder=True))
    assert text.split("\n")[0] == "Bolaget & Co AB väntar på din underskrift."

  def test_names_the_title_only_once_in_the_document_card(self) -> None:
    html = generate_signing_request_email_html(REQUEST)
    assert len(re.findall("Hyresavtal &quot;Kontoret&quot;", html)) == 2
    assert "3 sidor &middot; 2 undertecknare &middot; gäller till 17 oktober kl. 14:05" in html
    assert "1 sida &middot; 1 undertecknare &middot;" in generate_signing_request_email_html(replace(REQUEST, page_count=1, signer_count=1))
    assert ">gäller till 17 oktober kl. 14:05</div>" in generate_signing_request_email_html(replace(REQUEST, page_count=None, signer_count=None))

  def test_quotes_the_message_with_its_line_breaks_escaped(self) -> None:
    assert "&rdquo;Hej! Skriv under &lt;3<br>Tack&rdquo;" in generate_signing_request_email_html(REQUEST)
    for message in [None, "   "]:
      assert "&rdquo;" not in generate_signing_request_email_html(replace(REQUEST, message=message))

  def test_has_exactly_one_link_the_button(self) -> None:
    html = generate_signing_request_email_html(REQUEST)
    assert len(re.findall("<a ", html)) == 1
    assert 'href="https://app.accounted.se/signera/abc_DEF-123"' in html
    assert ">Läs och signera</a>" in html
    assert "Inget är signerat förrän du godkänner i BankID-appen." in html

  def test_draws_the_company_logo_at_its_size_or_the_initials_without_one(self) -> None:
    html = generate_signing_request_email_html(REQUEST)
    assert '<img src="https://storage.example.test/logos/c/logo-1.png" width="47" height="48" alt="Bolaget &amp; Co AB"' in html
    plain = generate_signing_request_email_html(replace(REQUEST, logo=None))
    assert "<img" not in plain
    assert ">BC</td>" in plain

  def test_says_whom_it_was_sent_for_and_through_which_platform(self) -> None:
    assert "Skickat för Bolaget &amp; Co AB med Accounted. Länken är personlig, vidarebefordra inte mejlet." in generate_signing_request_email_html(REQUEST)
    assert "med Byrån Ekonomi." in generate_signing_request_email_html(replace(REQUEST, platform_name="Byrån Ekonomi"))

  def test_escapes_a_hostile_title_message_and_link(self) -> None:
    html = generate_signing_request_email_html(
      replace(REQUEST, title='"><script>alert(1)</script>', signing_url='https://app.accounted.se/signera/x"onmouseover="y')
    )
    assert "<script>" not in html
    assert "&quot;&gt;&lt;script&gt;" in html
    assert 'x"onmouseover' not in html
    assert 'href="https://app.accounted.se/signera/x&quot;onmouseover=&quot;y"' in html

  def test_carries_the_same_in_the_text_version_with_the_link_in_clear(self) -> None:
    assert generate_signing_request_email_text(REQUEST) == "\n".join(
      [
        "Karin <Byrå> Andersson på Bolaget & Co AB ber dig signera ett dokument.",
        "",
        'Hyresavtal "Kontoret"',
        "3 sidor · 2 undertecknare · gäller till 17 oktober kl. 14:05",
        "",
        "”Hej! Skriv under <3\nTack”",
        "",
        "Läs och signera: https://app.accounted.se/signera/abc_DEF-123",
        "",
        "Du läser dokumentet och signerar med BankID. Inget är signerat förrän du godkänner i BankID-appen.",
        "",
        "Skickat för Bolaget & Co AB med Accounted. Länken är personlig, vidarebefordra inte mejlet.",
      ]
    )
    assert "”" not in generate_signing_request_email_text(replace(REQUEST, message=None))

  def test_never_uses_an_em_or_en_dash(self) -> None:
    for reminder in (False, True):
      for logo in (REQUEST.logo, None):
        d = replace(REQUEST, reminder=reminder, logo=logo)
        for out in (generate_signing_request_email_subject(d), generate_signing_request_email_text(d), generate_signing_request_email_html(d)):
          assert not _DASHES.search(out)


COMPLETED = SigningCompletedEmailData(
  company_name="Bolaget & Co AB",
  title='Hyresavtal "Kontoret"',
  completed_at="2026-10-17T12:05:00.000Z",
  signers=[
    SigningCompletedSigner(name="Anna <Andersson>", role="VD", signed_at="2026-10-17T11:00:00.000Z"),
    SigningCompletedSigner(name="Erik Eriksson", role=None, signed_at="2026-10-17T12:05:00.000Z"),
  ],
  page_count=3,
  verify_url="https://app.accounted.se/verifiera",
  logo=MailLogo(src="https://storage.example.test/logos/c/logo-1.png", width=160, height=40),
  platform_name="Accounted",
)


class TestSigningCompletedMail:
  def test_says_signerat_and_the_title_in_the_subject(self) -> None:
    assert generate_signing_completed_email_subject(COMPLETED) == 'Signerat: Hyresavtal "Kontoret"'

  def test_draws_the_request_mail_look_with_every_signer(self) -> None:
    html = generate_signing_completed_email_html(COMPLETED)
    assert '<img src="https://storage.example.test/logos/c/logo-1.png" width="160" height="40" alt="Bolaget &amp; Co AB"' in html
    assert "Dokumentet är signerat av alla</h1>" in html
    assert "3 sidor &middot; 2 av 2 har signerat &middot; slutfört 17 oktober 2026 kl. 14:05" in html
    assert 'Anna &lt;Andersson&gt;<br><span style="font-size: 13px; color: #6b6862;">VD</span>' in html
    assert 'Erik Eriksson<br><span style="font-size: 13px; color: #6b6862;">Undertecknare</span>' in html
    assert "17 okt 2026, 13:00<br>BankID" in html
    assert "<Andersson>" not in html
    assert "Signeringsbeviset sist i dokumentet visar vem som skrev under, som vad och när." in html
    assert ">BC</td>" in generate_signing_completed_email_html(replace(COMPLETED, logo=None))

  def test_links_the_verify_page_by_its_bare_address(self) -> None:
    html = generate_signing_completed_email_html(COMPLETED)
    assert '<a href="https://app.accounted.se/verifiera" style="color: #6b6862;">app.accounted.se/verifiera</a>' in html
    assert "Skickat för Bolaget &amp; Co AB med Accounted." in html
    assert len(re.findall("<a ", html)) == 1

  def test_carries_the_same_in_the_text_version(self) -> None:
    assert generate_signing_completed_email_text(COMPLETED) == "\n".join(
      [
        "Dokumentet är signerat av alla.",
        "",
        'Hyresavtal "Kontoret"',
        "3 sidor · 2 av 2 har signerat · slutfört 17 oktober 2026 kl. 14:05",
        "",
        "- Anna <Andersson>, VD (17 okt 2026, 13:00, BankID)",
        "- Erik Eriksson (17 okt 2026, 14:05, BankID)",
        "",
        "Den signerade kopian är bifogad. Signeringsbeviset sist i dokumentet visar vem som skrev under, som vad och när.",
        "",
        "Vill någon kontrollera att en kopia är äkta kan den laddas upp på https://app.accounted.se/verifiera.",
        "",
        "Skickat för Bolaget & Co AB med Accounted.",
      ]
    )

  def test_never_uses_an_em_or_en_dash(self) -> None:
    for out in (
      generate_signing_completed_email_subject(COMPLETED),
      generate_signing_completed_email_text(COMPLETED),
      generate_signing_completed_email_html(COMPLETED),
    ):
      assert not _DASHES.search(out)


_BRAND = cast(Any, SimpleNamespace(app_name="Byrån Ekonomi", domain="ekonomi.byran.se"))
_LOGO_URL = "https://storage.example.test/logos/c/logo-1.png"
_NO_BRAND = BrandSender(from_name=None, from_address=None, reply_to=None, brand=None)


@pytest.fixture
def mail_identity(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  state: dict[str, Any] = {"sender": _NO_BRAND, "brand": SigningSenderBrand(logo_url=_LOGO_URL, platform_name="Accounted"), "logo": None, "calls": []}
  state["logo"] = SigningLogo(data_url="data:image/png;base64,AA", width=494, height=505)

  async def get_sender_for_company(company_id: Any) -> BrandSender:
    return state["sender"]

  async def signing_sender_brand(company_id: Any) -> SigningSenderBrand:
    state["calls"].append(("brand", company_id))
    if isinstance(state["brand"], BaseException):
      raise state["brand"]
    return state["brand"]

  async def resolve_signing_logo(logo_url: str | None) -> SigningLogo | None:
    state["calls"].append(("logo", logo_url))
    if isinstance(state["logo"], BaseException):
      raise state["logo"]
    return state["logo"]

  # mailLogo scales the 494x505 PNG to the mail's 48 px box: 47x48 (corporate's leaf, stood in).
  def mail_logo(logo_url: str | None, logo: SigningLogo | None) -> MailLogo | None:
    return MailLogo(src=logo_url, width=47, height=48) if logo_url and logo else None

  monkeypatch.setattr(brand_sender, "get_sender_for_company", get_sender_for_company)
  monkeypatch.setattr(signing_brand, "signing_sender_brand", signing_sender_brand)
  monkeypatch.setattr(signing_logo, "resolve_signing_logo", resolve_signing_logo)
  monkeypatch.setattr(signing_logo, "mail_logo", mail_logo)
  return state


class TestSigningFromIdentity:
  def test_sends_a_brandless_company_as_company_via_platform_on_the_platform_address(self) -> None:
    assert signing_from_identity(_NO_BRAND, " Arcim Technology AB ", "Accounted") == SigningFromIdentity(
      from_name="Arcim Technology AB via Accounted", from_address=None, reply_to=None
    )
    assert signing_from_identity(_NO_BRAND, "  ", "Accounted").from_name == "Accounted"

  def test_keeps_a_brands_wl13_identity_as_it_is_without_via(self) -> None:
    branded = BrandSender(from_name="Byrån Ekonomi", from_address="noreply@byran.se", reply_to="kontakt@byran.se", brand=_BRAND)
    assert signing_from_identity(branded, "Bolaget AB", "Byrån Ekonomi") == SigningFromIdentity(
      from_name="Byrån Ekonomi", from_address="noreply@byran.se", reply_to="kontakt@byran.se"
    )
    unverified = BrandSender(from_name="Byrån Ekonomi", from_address=None, reply_to="kontakt@byran.se", brand=_BRAND)
    assert signing_from_identity(unverified, "Bolaget AB", "Byrån Ekonomi").from_name == "Byrån Ekonomi"


class TestResolveSigningMailIdentity:
  @pytest.mark.asyncio
  async def test_answers_the_sender_the_platform_and_the_logo_at_its_mail_size(self, mail_identity: dict[str, Any]) -> None:
    assert await resolve_signing_mail_identity("company-1", "Arcim Technology AB") == SigningMailIdentity(
      from_name="Arcim Technology AB via Accounted",
      from_address=None,
      reply_to=None,
      platform_name="Accounted",
      logo=MailLogo(src=_LOGO_URL, width=47, height=48),
    )
    assert ("brand", "company-1") in mail_identity["calls"]
    assert ("logo", _LOGO_URL) in mail_identity["calls"]

  @pytest.mark.asyncio
  async def test_still_mails_with_initials_when_the_logo_or_the_brand_lookup_fails(self, mail_identity: dict[str, Any]) -> None:
    mail_identity["logo"] = TimeoutError("timeout")
    assert (await resolve_signing_mail_identity("company-1", "Bolaget AB")).logo is None
    mail_identity["brand"] = RuntimeError("db down")
    mail_identity["sender"] = BrandSender(from_name="Byrån Ekonomi", from_address=None, reply_to="kontakt@byran.se", brand=_BRAND)
    assert await resolve_signing_mail_identity("company-1", "Bolaget AB") == SigningMailIdentity(
      from_name="Byrån Ekonomi", from_address=None, reply_to="kontakt@byran.se", platform_name="Byrån Ekonomi", logo=None
    )
