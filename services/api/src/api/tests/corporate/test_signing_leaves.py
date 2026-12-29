"""Ports of src/lib/signing/__tests__/bankid-provider.test.ts (8), certificate-pdf.test.ts (8), logo.test.ts (7), signable-file.test.ts
(7), subjects.test.ts (4) and visible-data.test.ts (12): the provider seam and the pure parts of a signing. The Signeringsbevis and the
stamp are also read back from their PDFs."""

import base64
import io
import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pypdfium2
import pytest
from api.auth import bankid
from api.common.pdf import logo as pdf_logo
from api.common.switches.signing_switch import arsredovisning_signing_enabled_for, signing_enabled_for, signing_rollout
from api.signing import bankid_provider, certificate_pdf
from api.signing.certificate_pdf import (
  SigningCertificateData,
  SigningCertificateSigner,
  SigningPdfFonts,
  bankid_initials,
  bare_url,
  prepare_signing_fonts,
  render_signing_certificate,
  render_stamp_strips,
  short_signing_id,
  signers_initials,
  stamp_line,
  swedish_genitive,
)
from api.signing.logo import SigningLogo, Size, company_initials, fit_logo, mail_logo, png_size, resolve_signing_logo
from api.signing.signable_file import SIGNABLE_FILE_ACCEPT, SIGNABLE_MIME_TYPE, is_signable_mime_type, signable_file_refusal
from api.signing.subjects import SigningSubject, bankid_name_matches_slot, subject_statement
from api.signing.types import SIGNING_MAX_DOCUMENT_BYTES
from api.signing.visible_data import (
  SignedPayload,
  build_user_non_visible_data,
  build_user_visible_data,
  markdown_safe,
  signature_binds_payload,
  signed_visible_text,
)
from PIL import Image
from structlog.testing import capture_logs

ARCIM = "C0000000-0000-4000-8000-0000000000A1"
OTHER = "00000000-0000-4000-8000-0000000000aa"


def b64(value: str) -> str:
  return base64.b64encode(value.encode()).decode()


async def _service(*_args: Any) -> None:
  return None


class TestResolveBankIdSigning:
  @pytest.fixture
  def asked(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    self.extension: Any = SimpleNamespace(id="tic", services=dict.fromkeys(bankid_provider.SERVICE_KEYS, _service))
    asked: list[str] = []
    monkeypatch.setattr(bankid, "is_bankid_enabled", lambda: True)

    def get(key: str) -> Any:
      asked.append(key)
      return self.extension

    monkeypatch.setattr(bankid_provider, "extension_registry", SimpleNamespace(get=get))
    return asked

  def test_answers_the_wired_services_from_the_tic_extension(self, asked: list[str]) -> None:
    provider = bankid_provider.resolve_bankid_signing()
    assert provider is not None
    assert asked == ["tic"]
    assert provider.start is _service

  def test_answers_none_with_bankid_off_without_asking_the_registry(self, asked: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bankid, "is_bankid_enabled", lambda: False)
    assert bankid_provider.resolve_bankid_signing() is None
    assert asked == []

  def test_answers_none_when_the_extension_is_not_registered(self, asked: list[str]) -> None:
    self.extension = None
    assert bankid_provider.resolve_bankid_signing() is None

  @pytest.mark.parametrize("missing", bankid_provider.SERVICE_KEYS)
  def test_answers_none_when_any_of_the_three_services_is_missing(self, asked: list[str], missing: str) -> None:
    del self.extension.services[missing]
    assert bankid_provider.resolve_bankid_signing() is None


class TestSigningEnabledFor:
  def test_is_off_for_everyone_unless_signing_enabled_opens_it(self) -> None:
    assert not signing_enabled_for(ARCIM, {})
    assert not signing_enabled_for(ARCIM, {"SIGNING_ENABLED": "0"})
    assert not signing_enabled_for(ARCIM, {"SIGNING_ENABLED": "yes"})
    assert not signing_enabled_for(None, {"SIGNING_ENABLED": OTHER})

  @pytest.mark.parametrize("value", ["1", " TRUE ", "*"])
  def test_opens_for_every_company_on_1_true_or_star(self, value: str) -> None:
    assert signing_rollout({"SIGNING_ENABLED": value}) == "all"
    assert signing_enabled_for(OTHER, {"SIGNING_ENABLED": value})

  def test_opens_only_for_the_listed_companies_whatever_their_case_and_spaces(self) -> None:
    env = {"SIGNING_ENABLED": f" {ARCIM} ,{ARCIM}"}
    assert signing_rollout(env) == [ARCIM.lower()]
    assert signing_enabled_for(ARCIM.lower(), env)
    assert not signing_enabled_for(OTHER, env)

  def test_the_arsredovisning_needs_both_rollouts(self) -> None:
    assert not arsredovisning_signing_enabled_for(ARCIM, {"SIGNING_ENABLED": "1"})
    assert not arsredovisning_signing_enabled_for(ARCIM, {"SIGNING_ARSREDOVISNING_ENABLED": "1"})
    assert arsredovisning_signing_enabled_for(ARCIM, {"SIGNING_ENABLED": "1", "SIGNING_ARSREDOVISNING_ENABLED": ARCIM})
    assert not arsredovisning_signing_enabled_for(OTHER, {"SIGNING_ENABLED": "1", "SIGNING_ARSREDOVISNING_ENABLED": ARCIM})


CERTIFICATE = SigningCertificateData(
  request_id="1569bce7-031f-4dd9-8497-bcc8cea485f5",
  title="Hyresavtal",
  company_name="Arcim Technology AB",
  org_number="5595386219",
  logo=None,
  requester="Karin Byråsson",
  created_at="2026-10-17T11:00:00Z",
  completed_at="2026-10-18T12:05:00Z",
  file_name="hyresavtal.pdf",
  original_page_count=3,
  sha256="ab" * 32,
  signers=[],
  annual_report_date=None,
  verify_url="https://app.fortknox.se/verifiera",
  platform_name="Fortknox",
  fonts=certificate_pdf.BUNDLED_FONTS,
)


def signers(count: int) -> list[SigningCertificateSigner]:
  return [SigningCertificateSigner(f"Anna Nummer{i}", "VD", "Anna", f"Efternamn{i}", "19900101-XXXX", "2026-10-18T12:05:00Z") for i in range(count)]


def page_texts(pdf: bytes) -> list[str]:
  return [page.get_textpage().get_text_range().replace("\r\n", "\n") for page in pypdfium2.PdfDocument(pdf)]


class TestCertificate:
  def test_the_short_id_is_the_first_8_hex_digits_of_the_request_id_upper_cased(self) -> None:
    assert short_signing_id("1569bce7-031f-4dd9-8497-bcc8cea485f5") == "1569BCE7"

  def test_a_bare_url_drops_the_scheme_and_a_trailing_slash(self) -> None:
    assert bare_url("https://app.accounted.se/verifiera") == "app.accounted.se/verifiera"
    assert bare_url("http://ekonomi.byran.se/verifiera/") == "ekonomi.byran.se/verifiera"

  def test_initials_take_the_first_given_name_and_the_last_surname_as_bankid_gives_them(self) -> None:
    assert bankid_initials("Anna", "Andersson") == "AA"
    assert bankid_initials("Erik", "Berg Lund") == "EL"
    assert bankid_initials("anna maria", "af ström") == "AS"
    assert bankid_initials("Åsa", "Öberg-Lind") == "ÅÖ"

  def test_lists_at_most_six_signers_then_how_many_more(self) -> None:
    def people(n: int) -> list[tuple[str, str]]:
      return [(chr(65 + i), "Berg") for i in range(n)]

    assert signers_initials(people(2)) == "AB, BB"
    assert signers_initials(people(6)) == "AB, BB, CB, DB, EB, FB"
    assert signers_initials(people(9)) == "AB, BB, CB, DB, EB, FB +3"

  def test_the_stamp_says_who_signed_with_bankid_the_short_id_and_where_a_copy_is_checked(self) -> None:
    line = stamp_line(initials="JW, EM", request_id="1569bce7-031f-4dd9-8497-bcc8cea485f5", verify_url="https://app.accounted.se/verifiera")
    assert line == "Signerat med BankID av JW, EM · ID 1569BCE7 · app.accounted.se/verifiera"

  def test_the_genitive_adds_s_after_an_abbreviation_or_a_digit_nothing_after_s_x_or_z_and_s_otherwise(self) -> None:
    assert swedish_genitive("Arcim Technology AB") == "Arcim Technology AB:s"
    assert swedish_genitive("Bygg 24") == "Bygg 24:s"
    assert swedish_genitive("Anna Svensson") == "Anna Svenssons"
    assert swedish_genitive("Kompass") == "Kompass"
    assert swedish_genitive("Kafé Linné") == "Kafé Linnés"

  def test_uses_the_bundled_source_fonts(self) -> None:
    assert prepare_signing_fonts() == SigningPdfFonts(sans="Source Sans 3", serif="Source Serif 4", mono="Courier")

  def test_falls_back_to_the_standard_fonts_rather_than_leaving_the_request_unsealed(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setattr(certificate_pdf, "FONTS_DIR", tmp_path)
    with capture_logs() as logs:
      assert prepare_signing_fonts() == SigningPdfFonts(sans="Helvetica", serif="Times-Roman", mono="Courier")
    assert [entry["log_level"] for entry in logs] == ["warning"]

  @pytest.mark.asyncio
  async def test_its_page_numbers_follow_the_original_and_no_signer_is_split_between_pages(self) -> None:
    pages = page_texts(await render_signing_certificate(replace(CERTIFICATE, signers=signers(20))))
    assert [f"Sida {4 + i} ({3 + len(pages)}) · Signerat via Fortknox" in page for i, page in enumerate(pages)] == [True] * len(pages)
    assert len(pages) == 3
    for i in range(20):
      assert [(f"Nummer{i}\n" in page, f"EFTERNAMN{i}\n" in page) for page in pages].count((True, True)) == 1
    assert all("Signeringsbevis\nID 1569BCE7" in page for page in pages)

  @pytest.mark.asyncio
  async def test_the_box_that_says_where_a_copy_is_checked_ends_the_last_page(self) -> None:
    for count in (1, 5, 14):
      document = pypdfium2.PdfDocument(await render_signing_certificate(replace(CERTIFICATE, signers=signers(count))))
      last = document[len(document) - 1].get_textpage()
      found = last.search("Kontrollera att kopian är äkta").get_next()
      assert found is not None
      _, bottom, _, _ = last.get_charbox(found[0])
      assert 100 < bottom < 140

  @pytest.mark.asyncio
  async def test_draws_a_stamp_strip_of_each_width(self) -> None:
    pdf = await render_stamp_strips(text="Signerat med BankID av JW", widths=[595.28, 400, 842], fonts=CERTIFICATE.fonts)
    document = pypdfium2.PdfDocument(pdf)
    assert [tuple(round(side) for side in page.get_size()) for page in document] == [(595, 12), (400, 12), (842, 12)]
    assert page_texts(pdf) == ["Signerat med BankID av JW"] * 3


def png(width: int, height: int) -> bytes:
  out = io.BytesIO()
  Image.new("RGBA", (width, height), "#000000").save(out, "PNG")
  return out.getvalue()


class TestLogo:
  def test_reads_the_width_and_height_of_a_png_and_nothing_else(self) -> None:
    assert png_size(png(494, 505)) == Size(494, 505)
    assert png_size(b"GIF89a and more bytes than twenty four") is None
    assert png_size(bytes(4)) is None

  @pytest.fixture
  def resolver(self, monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    asked: list[str | None] = []

    async def embeddable_logo_url(logo_url: str | None) -> str | None:
      asked.append(logo_url)
      return self.answer

    self.answer: str | None = None
    monkeypatch.setattr(pdf_logo, "embeddable_logo_url", embeddable_logo_url)
    return asked

  @pytest.mark.asyncio
  async def test_answers_the_drawable_png_and_its_size_from_the_guarded_resolver(self, resolver: list[str | None]) -> None:
    self.answer = f"data:image/png;base64,{base64.b64encode(png(300, 100)).decode()}"
    url = "https://storage.example.test/logos/c/logo-1.webp"
    assert await resolve_signing_logo(url) == SigningLogo(self.answer, 300, 100)
    assert resolver == [url]

  @pytest.mark.asyncio
  async def test_answers_none_without_a_logo_when_the_guard_refused_it_or_when_only_the_raw_url_came_back(self, resolver: list[str | None]) -> None:
    assert await resolve_signing_logo(None) is None
    assert resolver == []
    assert await resolve_signing_logo("https://10.0.0.1/logo.png") is None
    self.answer = "https://storage.example.test/logos/c/logo-1.png"
    assert await resolve_signing_logo(self.answer) is None

  def test_keeps_the_aspect_ratio_inside_the_box(self) -> None:
    box = Size(160, 48)
    assert fit_logo(494, 505, box) == Size(47, 48)
    assert fit_logo(600, 150, box) == Size(160, 40)
    assert fit_logo(20, 10, box) == Size(96, 48)

  def test_a_mail_links_the_stored_https_url_at_its_display_size_for_png_jpeg_and_gif(self) -> None:
    logo = SigningLogo("data:image/png;base64,AA", 600, 150)
    linked = mail_logo("https://storage.example.test/logos/c/logo-1.png", logo)
    assert linked is not None
    assert (linked.src, linked.width, linked.height) == ("https://storage.example.test/logos/c/logo-1.png", 160, 40)
    upper = mail_logo("https://storage.example.test/logos/c/logo-1.JPG", logo)
    assert upper is not None
    assert upper.src == "https://storage.example.test/logos/c/logo-1.JPG"

  def test_a_mail_draws_initials_for_formats_mail_clients_drop_plain_http_a_data_url_or_an_unreadable_logo(self) -> None:
    logo = SigningLogo("data:image/png;base64,AA", 600, 150)
    for url in (
      "https://storage.example.test/logos/c/logo-1.webp",
      "https://storage.example.test/logos/c/logo.svg",
      "http://storage.example.test/logos/c/logo-1.png",
      "data:image/png;base64,AA",
      "not a url",
      None,
    ):
      assert mail_logo(url, logo) is None
    assert mail_logo("https://storage.example.test/logos/c/logo-1.png", None) is None

  def test_initials_are_the_first_letters_of_the_first_two_words_that_are_not_a_legal_form(self) -> None:
    names = ["Arcim Technology AB", "Bolaget & Co AB", "Ängsbacka Fårö AB", "Bolaget AB", "örebro bygg hb", "AB"]
    assert [company_initials(name) for name in names] == ["AT", "BC", "ÄF", "B", "ÖB", "A"]


class TestSignableFile:
  def test_takes_a_pdf_and_nothing_else(self) -> None:
    assert is_signable_mime_type("application/pdf")
    docx = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    assert not any(is_signable_mime_type(mime) for mime in ("image/png", docx, "application/octet-stream", "", None))

  def test_lets_a_pdf_through(self) -> None:
    assert signable_file_refusal({"name": "avtal.pdf", "type": "application/pdf", "size": 120_000}) is None

  def test_reads_the_type_from_the_extension_when_the_browser_declared_none_or_only_the_generic_one(self) -> None:
    assert signable_file_refusal({"name": "Avtal.PDF", "type": "", "size": 120_000}) is None
    assert signable_file_refusal({"name": "avtal.pdf", "type": "application/octet-stream", "size": 120_000}) is None

  @pytest.mark.parametrize(
    ("name", "mime"),
    [
      ("avtal.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
      ("kvitto.jpg", "image/jpeg"),
      ("avtal.pdf", "image/png"),
      ("avtal", ""),
      (None, None),
    ],
  )
  def test_refuses_what_is_not_a_pdf_whatever_its_name_says(self, name: str | None, mime: str | None) -> None:
    assert signable_file_refusal({"name": name, "type": mime, "size": 120_000}) == "not_pdf"

  def test_refuses_a_pdf_over_the_signing_limit_and_takes_one_exactly_at_it(self) -> None:
    file = {"name": "avtal.pdf", "type": "application/pdf"}
    assert signable_file_refusal({**file, "size": SIGNING_MAX_DOCUMENT_BYTES}) is None
    assert signable_file_refusal({**file, "size": SIGNING_MAX_DOCUMENT_BYTES + 1}) == "too_large"

  def test_names_the_type_before_the_size(self) -> None:
    assert signable_file_refusal({"name": "film.mov", "type": "video/quicktime", "size": SIGNING_MAX_DOCUMENT_BYTES * 4}) == "not_pdf"

  def test_offers_pdfs_only_by_extension_and_by_type(self) -> None:
    assert SIGNABLE_FILE_ACCEPT.split(",") == [".pdf", SIGNABLE_MIME_TYPE]


class TestSubjects:
  def test_matches_the_slot_first_name_among_the_given_names_and_the_last_word_among_the_surnames(self) -> None:
    assert bankid_name_matches_slot("Anna Svensson", "Anna Maria", "Svensson")
    assert bankid_name_matches_slot("Maria Svensson", "Anna Maria", "Svensson")
    assert bankid_name_matches_slot("Anna Berg", "Anna", "Svensson Berg")
    assert bankid_name_matches_slot("anna-karin ÖSTLUND", "Anna-Karin", "Östlund")

  def test_refuses_another_first_name_another_surname_or_a_single_word(self) -> None:
    assert not bankid_name_matches_slot("Kalle Svensson", "Karl Gustav", "Svensson")
    assert not bankid_name_matches_slot("Anna Svensson", "Anna", "Berg")
    assert not bankid_name_matches_slot("Svensson", "Anna", "Svensson")
    assert not bankid_name_matches_slot("Kim", "Kim", "Kim")

  def test_says_what_a_board_member_signs_with_the_fiscal_year_and_the_role(self) -> None:
    subject = SigningSubject("a" * 64, "2026-01-01", "2026-12-31")
    assert subject_statement(subject, "Styrelseledamot", "Solkatt AB") == (
      "Jag skriver under årsredovisningen för Solkatt AB för räkenskapsåret 2026-01-01 till 2026-12-31 som styrelseledamot."
    )

  def test_leaves_a_plain_request_to_the_default_statement(self) -> None:
    assert subject_statement(SigningSubject(), "Hyresgäst", "Solkatt AB") is None


PAYLOAD: SignedPayload = {
  "v": 1,
  "kind": "accounted.signing",
  "request": "11111111-1111-4111-8111-111111111111",
  "signer": "22222222-2222-4222-8222-222222222222",
  "sha256": "ab" * 32,
}


def signature_xml(*, visible: str | None = None, non_visible: str | None = None, raw: bool = False, prefix: str = "") -> str:
  """The XML-DSig as TIC answers it: base64 of the XML, the BankID data base64 inside."""
  p = f"{prefix}:" if prefix else ""
  shown = [
    f"<{p}{tag}{attributes}>{value if raw else b64(value)}</{p}{tag}>"
    for tag, attributes, value in (("usrVisibleData", ' charset="UTF-8" visible="wysiwys"', visible), ("usrNonVisibleData", "", non_visible))
    if value is not None
  ]
  return b64(
    '<?xml version="1.0" encoding="UTF-8" standalone="no"?><Signature xmlns="http://www.w3.org/2000/09/xmldsig#"><SignedInfo/>'
    + f"<SignatureValue>c2ln</SignatureValue><Object><{p}bankIdSignedData xmlns{f':{prefix}' if prefix else ''}="
    + f'"http://www.bankid.com/signature/v1.0.0/types"><{p}srvInfo><{p}name>cn=TIC</{p}name></{p}srvInfo>{"".join(shown)}'
    + f"</{p}bankIdSignedData></Object></Signature>"
  )


class TestVisibleData:
  def test_strips_the_characters_that_start_formatting_and_every_line_break_and_collapses_spaces(self) -> None:
    assert markdown_safe("Hyres*avtal* | #1 + bilaga\n\nrad två\t ") == "Hyresavtal 1 bilaga rad två"
    assert markdown_safe("Rad ett\r\nRad två") == "Rad ett Rad två"
    assert markdown_safe("# Rubrik") == "Rubrik"
    assert markdown_safe("+ punkt") == "punkt"

  def test_leaves_no_trailing_or_leading_space_and_keeps_swedish_letters(self) -> None:
    assert markdown_safe("  Åsa Öberg  ") == "Åsa Öberg"
    assert markdown_safe("Bolaget AB *") == "Bolaget AB"

  def visible(self, **overrides: Any) -> str:
    given = {
      "title": "Hyresavtal *2026*",
      "company_name": "Bolaget # AB",
      "file_name": "hyres\navtal.pdf",
      "sha256": "abcdef0123456789" * 4,
      "signer_name": "Anna *Andersson*",
      "role_label": "VD",
    }
    return build_user_visible_data(**{**given, **overrides})

  def test_says_what_is_signed_by_whom_which_file_and_the_start_of_its_checksum_with_peoples_text_made_safe(self) -> None:
    assert self.visible().split("\n") == [
      "# Signera dokument",
      "",
      "Jag signerar *Hyresavtal 2026* för Bolaget AB.",
      "",
      "+ Undertecknare: Anna Andersson, VD",
      "+ Fil: hyres avtal.pdf",
      "+ Kontrollsumma (SHA-256): abcdef0123456789",
    ]

  def test_leaves_the_role_out_when_there_is_none(self) -> None:
    assert "+ Undertecknare: Anna Andersson\n" in self.visible(role_label=None)

  def test_replaces_the_default_statement_made_safe_too_when_one_is_given(self) -> None:
    shown = self.visible(statement="Vi intygar *att* årsredovisningen\när riktig.")
    assert "\nVi intygar att årsredovisningen är riktig.\n" in shown
    assert "Jag signerar" not in shown

  def test_the_hidden_payload_is_json_read_back_unchanged(self) -> None:
    with_content: SignedPayload = {**PAYLOAD, "content_hash": "cd" * 32}
    assert json.loads(build_user_non_visible_data(PAYLOAD)) == PAYLOAD
    assert json.loads(build_user_non_visible_data(with_content)) == with_content

  def test_accepts_the_payload_carried_base64_as_bankid_carries_it(self) -> None:
    hidden = build_user_non_visible_data(PAYLOAD)
    assert signature_binds_payload(signature_xml(visible="text", non_visible=hidden), hidden)

  def test_accepts_the_payload_carried_raw_and_under_a_namespace_prefix(self) -> None:
    hidden = build_user_non_visible_data(PAYLOAD)
    assert signature_binds_payload(signature_xml(non_visible=hidden, raw=True), hidden)
    assert signature_binds_payload(signature_xml(visible="text", non_visible=hidden, prefix="bankid"), hidden)

  def test_refuses_a_signature_of_another_document_or_another_signer(self) -> None:
    hidden = build_user_non_visible_data(PAYLOAD)
    others: list[SignedPayload] = [{**PAYLOAD, "sha256": "ef" * 32}, {**PAYLOAD, "signer": "33333333-3333-4333-8333-333333333333"}]
    for other in others:
      assert not signature_binds_payload(signature_xml(visible="text", non_visible=build_user_non_visible_data(other)), hidden)

  def test_refuses_a_signature_that_carries_no_hidden_payload_and_one_that_is_not_xml_at_all(self) -> None:
    hidden = build_user_non_visible_data(PAYLOAD)
    assert not signature_binds_payload(signature_xml(visible="text"), hidden)
    assert not signature_binds_payload(b64("not xml"), hidden)
    assert not signature_binds_payload("", hidden)

  def test_reads_the_text_the_bankid_app_showed_out_of_the_signature(self) -> None:
    shown = "# Signera dokument\n\nJag signerar *Hyresavtal* för Bolaget AB."
    assert signed_visible_text(signature_xml(visible=shown, non_visible="x")) == shown
    assert signed_visible_text(signature_xml(visible=shown, non_visible="x", prefix="ns2")) == shown

  def test_answers_none_when_the_signature_carries_no_visible_text_or_only_whitespace(self) -> None:
    assert signed_visible_text(signature_xml(non_visible="x")) is None
    assert signed_visible_text(signature_xml(visible="   ", non_visible="x")) is None
