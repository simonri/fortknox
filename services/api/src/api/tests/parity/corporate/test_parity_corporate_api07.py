"""Parity of corporate.api.07 part 1 with Accounted: a signing's moments, the logo and the initials, the texts of the BankID app and
what the Signeringsbevis prints. docs/port/tools/parity/record_corporate_api07.py records the fixtures."""

import re
from collections.abc import Callable
from typing import Any

from api.signing.certificate_pdf import (
  STANDARD_FONTS,
  SigningCertificateData,
  SigningCertificateSigner,
  bankid_initials,
  bare_url,
  render_certificate_html,
  signers_initials,
  swedish_genitive,
)
from api.signing.format import format_signing_moment, format_signing_short_moment, stockholm_day
from api.signing.logo import SigningLogo, Size, company_initials, fit_logo, mail_logo
from api.signing.subjects import SigningSubject, bankid_name_matches_slot, subject_statement
from api.signing.visible_data import build_user_non_visible_data, build_user_visible_data, markdown_safe, signature_binds_payload, signed_visible_text
from api.tests.parity.conftest import ParityCase, load_parity, parity_diff
from api.tests.parity.corporate.printed import printed_texts


def _cases(name: str) -> list[ParityCase]:
  cases = load_parity(f"corporate/signing_{name}.expected.json.gz").cases
  assert cases
  return cases


def _answer(format_: Callable[[str], str], iso: str) -> str | None:
  try:
    return format_(iso)
  except ValueError:
    return None


def test_the_moments() -> None:
  for case in _cases("moment"):
    (iso,) = case.args
    result = {"moment": _answer(format_signing_moment, iso), "short": _answer(format_signing_short_moment, iso), "day": _answer(stockholm_day, iso)}
    assert not parity_diff(result, case.result, iso)


def test_the_names() -> None:
  matched = 0
  for case in _cases("names"):
    company, given, surname = case.args
    result = {
      "initials": company_initials(company),
      "genitive": swedish_genitive(company),
      "bankid": bankid_initials(given, surname),
      "several": signers_initials([(given, surname)] * (len(company.encode("utf-16-le")) // 2 % 9)),
      "matches": bankid_name_matches_slot(company, given, surname),
      "safe": markdown_safe(company),
    }
    assert not parity_diff(result, case.result, repr(case.args))
    matched += result["matches"]
  assert matched


def test_the_logos() -> None:
  linked = 0
  for case in _cases("logos"):
    url, width, height, box = case.args
    mail = mail_logo(url, SigningLogo("data:image/png;base64,AA", width, height))
    result = {
      "fitted": fit_logo(width, height, Size(box["width"], box["height"]))._asdict(),
      "mail": {"src": mail.src, "width": mail.width, "height": mail.height} if mail else None,
      "bare": bare_url(url or ""),
    }
    assert not parity_diff(result, case.result, repr(case.args))
    linked += mail is not None
  assert linked


def test_what_the_bankid_app_shows() -> None:
  for case in _cases("shown"):
    given, about, role, payload = case.args
    statement = subject_statement(SigningSubject(about.get("contentHash"), about.get("periodStart"), about.get("periodEnd")), role, given["companyName"])
    result = {
      "statement": statement,
      "visible": build_user_visible_data(
        title=given["title"], company_name=given["companyName"], file_name=given["fileName"], sha256=given["sha256"],
        signer_name=given["signerName"], role_label=role, statement=statement,
      ),
      "hidden": build_user_non_visible_data(payload),
    }  # fmt: skip
    assert not parity_diff(result, case.result, repr(case.args))


def test_what_a_signature_carries() -> None:
  bound = 0
  for case in _cases("signature"):
    xml, hidden = case.args
    result = {"binds": signature_binds_payload(xml, hidden), "text": signed_visible_text(xml)}
    assert not parity_diff(result, case.result, repr(case.args))
    bound += result["binds"]
  assert bound > 20


def _certificate(d: dict[str, Any]) -> SigningCertificateData:
  return SigningCertificateData(
    request_id=d["requestId"],
    title=d["title"],
    company_name=d["companyName"],
    org_number=d["orgNumber"],
    logo=SigningLogo(d["logo"]["dataUrl"], int(d["logo"]["width"]), int(d["logo"]["height"])) if d["logo"] else None,
    requester=d["requester"],
    created_at=d["createdAt"],
    completed_at=d["completedAt"],
    file_name=d["fileName"],
    original_page_count=int(d["originalPageCount"]),
    sha256=d["sha256"],
    signers=[
      SigningCertificateSigner(s["name"], s["role"], s["bankidGivenName"], s["bankidSurname"], s["personnummerMasked"], s["signedAt"]) for s in d["signers"]
    ],
    annual_report_date=d["annualReportDate"],
    sealed_with_original=d["sealed"]["originalAttached"] if d["sealed"] else None,
    verify_url=d["verifyUrl"],
    platform_name=d["platformName"],
    fonts=STANDARD_FONTS,
  )


def test_what_the_signeringsbevis_prints() -> None:
  for case in _cases("bevis"):
    (data,) = case.args
    # The link is part of its sentence.
    html = re.sub(r"</?a\b[^>]*>", "", render_certificate_html(_certificate(data)))
    ((*printed,),) = printed_texts(html)
    footer = printed.index("Signeringsbevis · ID 1569BCE7")
    # The running footer comes first in the page's HTML, last in react-pdf's tree, whose texts leave out the page number and the link.
    assert printed.pop(footer + 1) == " · Signerat via Fortknox"
    printed.append(printed.pop(footer))
    printed = [text.replace("app.example.se/verifiera", "") for text in printed]
    assert [" ".join(text.split()) for text in printed] == [" ".join(text.split()) for text in case.result if text.strip()], str(data)
