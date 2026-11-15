"""Port of src/lib/email/__tests__/domain-name.test.ts (RESEND_FROM_EMAIL, RESEND_INBOUND_DOMAIN and NEXT_PUBLIC_APP_URL
are the FORTKNOX_MAIL_FROM, FORTKNOX_MAIL_INBOUND_DOMAIN and FORTKNOX_FRONTEND_BASE_URL settings)."""

import pytest
from api.mailer.domain_name import is_reserved_sender_domain, is_valid_hostname, normalize_domain_name, normalize_sender_local_part
from api.settings import settings


class TestNormalizeDomainName:
  def test_lowercases_and_strips_trailing_dots(self) -> None:
    assert normalize_domain_name("Faktura.HansBolag.SE.") == "faktura.hansbolag.se"

  def test_accepts_a_pasted_url(self) -> None:
    assert normalize_domain_name("https://hansbolag.se/kontakt?x=1") == "hansbolag.se"

  def test_accepts_a_pasted_email_address(self) -> None:
    assert normalize_domain_name("faktura@hansbolag.se") == "hansbolag.se"

  def test_punycodes_swedish_idn_domains(self) -> None:
    result = normalize_domain_name("blåbär.se")
    assert result is not None
    assert result.startswith("xn--")
    assert result.endswith(".se")

  def test_rejects_hostnames_without_a_dot_empty_input_and_ip_addresses(self) -> None:
    assert normalize_domain_name("nodots") is None
    assert normalize_domain_name("") is None
    assert normalize_domain_name("   ") is None
    assert normalize_domain_name("192.168.0.1") is None


class TestIsReservedSenderDomain:
  def test_flags_the_platform_sender_domain_the_inbound_domain_the_app_host_and_their_subdomains(self, monkeypatch: pytest.MonkeyPatch) -> None:
    # The platform sender is configured in its display form; the bare address is taken out of it.
    monkeypatch.setattr(settings, "MAIL_FROM", "Platform <noreply@platform.example>")
    monkeypatch.setattr(settings, "MAIL_INBOUND_DOMAIN", "inbox.platform.example")
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "https://app.other.example")
    assert is_reserved_sender_domain("platform.example") is True
    assert is_reserved_sender_domain("mail.platform.example") is True
    assert is_reserved_sender_domain("inbox.platform.example") is True
    assert is_reserved_sender_domain("app.other.example") is True
    assert is_reserved_sender_domain("APP.OTHER.EXAMPLE") is True
    assert is_reserved_sender_domain("hansbolag.example") is False
    assert is_reserved_sender_domain("notplatform.example") is False


class TestIsValidHostname:
  def test_accepts_ordinary_hostnames_and_rejects_malformed_labels(self) -> None:
    assert is_valid_hostname("hansbolag.se") is True
    assert is_valid_hostname("-bad.se") is False
    assert is_valid_hostname("bad-.se") is False
    assert is_valid_hostname("a.b") is False  # too short


class TestNormalizeSenderLocalPart:
  def test_lowercases_and_accepts_dot_hyphen_underscore(self) -> None:
    assert normalize_sender_local_part("Faktura") == "faktura"
    assert normalize_sender_local_part("ekonomi.ab_1-x") == "ekonomi.ab_1-x"

  def test_rejects_trailing_and_consecutive_dots_dot_atom_rule(self) -> None:
    assert normalize_sender_local_part("faktura.") is None
    assert normalize_sender_local_part("fak..tura") is None
    assert normalize_sender_local_part("fak.tura") == "fak.tura"

  def test_rejects_header_breaking_or_out_of_alphabet_input(self) -> None:
    assert normalize_sender_local_part("") is None
    assert normalize_sender_local_part(".faktura") is None
    assert normalize_sender_local_part("fak tura") is None
    assert normalize_sender_local_part("fak<tura>") is None
    assert normalize_sender_local_part("faktura@x") is None
    assert normalize_sender_local_part("a" * 65) is None


class TestReservedAppHostWhatwg:
  """Fortknox addition: the app host is `new URL(...).hostname`, so an IDN host is compared punycoded."""

  def test_flags_an_idn_app_host_and_its_subdomains(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "MAIL_FROM", "")
    monkeypatch.setattr(settings, "MAIL_INBOUND_DOMAIN", "")
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "https://Blåbär.se/app")
    domain = normalize_domain_name("faktura.blåbär.se")
    assert domain == "faktura.xn--blbr-noae.se"
    assert is_reserved_sender_domain(domain)
    assert is_reserved_sender_domain("xn--blbr-noae.se")
    assert not is_reserved_sender_domain("blbr.se")
