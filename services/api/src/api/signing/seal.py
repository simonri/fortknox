"""Sealing a completed signing request (port of src/lib/signing/seal.ts): two documents into the archive.

  - The signed PDF (signed_pdf.py): the original pages, each with a stamp in its bottom margin ("Signerat med BankID av JW, EM · ID 1569BCE7 ·
    <verify URL>"), plus the Signeringsbevis page(s): who signed, as what, when, with BankID, the masked personnummer and the document's
    SHA-256 (certificate_pdf.py). Shareable: it carries no full personnummer.
  - Bevispaket.zip: the original PDF, each signer's BankID signature (XML-DSig, which carries the full personnummer) and OCSP response, and a
    manifest. With it anyone can extract the original, hash it and match the hash inside each signature without us; it is the signed original
    the company keeps (BFL 7 kap: in the format and content it had).

With a seal certificate configured (pades_seal.py, SIGNING_SEAL_*) the signed PDF is also self-contained: it carries the original (up to
_SEALED_COPY_ORIGINAL_MAX_BYTES) and a manifest as attachments and is sealed and timestamped (PAdES), so whoever holds it can check it in a
PDF reader without us. The manifest names each BankID signature by its SHA-256; the signatures themselves stay in the evidence package. A seal
that fails holds the copy back for a retry, and after _SEAL_GIVE_UP_AFTER_MS the copy is archived without it rather than never.

Both are written in the requester's name, once: the request takes its sealed copies only while they are NULL. The original is re-hashed
against document_sha256 first, so a changed file is never sealed. A failed seal is retried on a later read (ensure_sealed).

The seal that wins mails the signed PDF to every signer with an address and to the sender (never the evidence package: it carries every
signer's full personnummer). The signed copy's own SHA-256 is what /verifiera looks up (verify.py), and its evidence page says so."""

import base64
import io
import json
import time
import unicodedata
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import document_service
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.companies.branding_config import get_branding
from api.logging import Logger
from api.mailer import brand_sender, send_signing_completed
from api.mailer.send_signing_completed import SignedPdf
from api.mailer.signing_completed_templates import SigningCompletedSigner
from api.signing import brand as signing_brand
from api.signing import pades_seal, repository
from api.signing.certificate_pdf import SigningCertificateData, SigningCertificateSigner, prepare_signing_fonts
from api.signing.document import download_document_bytes, pdf_page_count, sha256_hex
from api.signing.format import stockholm_day
from api.signing.logo import SigningLogo, resolve_signing_logo
from api.signing.requests import describe_requester
from api.signing.signed_pdf import SignedPdfAttachment, build_signed_pdf
from api.signing.types import SIGNING_MAX_DOCUMENT_BYTES
from api.transactions.payments.order_release import keep_written

# A completed request whose seal has not landed for this long is sealed again on read.
_SEAL_RETRY_AFTER_MS: Final = 2 * 60 * 1000
# A seal that still fails this long after the last signature no longer holds the signed copy back.
_SEAL_GIVE_UP_AFTER_MS: Final = 15 * 60 * 1000
# The original rides along inside a sealed copy up to this size. The copy is mailed to every signer, and with a larger original inside it
# would outgrow what the largest signed copy already weighs; the manifest then still carries the original's SHA-256.
_SEALED_COPY_ORIGINAL_MAX_BYTES: Final = SIGNING_MAX_DOCUMENT_BYTES // 2
_EVIDENCE_NOTE: Final = """\
Each BankID signature (XML-DSig, with the signer's full personnummer) and its OCSP response is kept in the sender's \
evidence package; signature_sha256 and ocsp_sha256 are the SHA-256 of those files."""
# What the BankID signatures are, as both manifests say it.
_SIGNING_METHOD: Final = "BankID (TIC Identity), XML-DSig with OCSP; userNonVisibleData carries {request, signer, sha256}"
_ARCHIVED: Final = {"upload_source": "system", "extractionOwner": "none"}
_NOT_IN_A_SLUG: Final = js_re(r"[^\w\s-]")
_WHITESPACE: Final = js_re(r"\s+")


@dataclass(frozen=True, slots=True)
class SealedCopies:
  signed_document_id: str
  evidence_document_id: str


@dataclass(frozen=True, slots=True)
class _Evidence:
  """One signer's BankID signature, and their line in the manifests."""

  xml: bytes
  ocsp: bytes
  entry: dict[str, Any]


@dataclass(frozen=True, slots=True)
class _Sealed:
  copies: SealedCopies
  request: dict[str, Any]
  signers: list[dict[str, Any]]
  certificate: SigningCertificateData
  pdf: SignedPdf


def _slug(value: str) -> str:
  words = js_trim(_NOT_IN_A_SLUG.sub("", unicodedata.normalize("NFKD", value)))
  return _WHITESPACE.sub("-", words).lower()[:60] or "dokument"


def _bankid_name(signer: Mapping[str, Any]) -> str:
  return js_trim(f"{signer['bankid_given_name']} {signer['bankid_surname']}")


def _json(value: dict[str, Any]) -> bytes:
  return json.dumps(value, ensure_ascii=False, indent=2).encode()


async def _certificate_brand(session: AsyncSession, company_id: str, log: Logger) -> tuple[SigningLogo | None, str]:
  """The company's logo and platform for the evidence page; a lookup that fails draws initials, never blocks the seal."""
  logo: SigningLogo | None = None
  platform_name = get_branding().app_name
  what = "brand"
  try:
    async with session.begin_nested():
      brand = await signing_brand.signing_sender_brand(company_id, session=session)
    platform_name, what = brand.platform_name, "logo"
    logo = await resolve_signing_logo(brand.logo_url)
  except Exception as e:
    log.warning(f"signing certificate {what} unavailable, sealing without it", companyId=company_id, error=str(e))
  return logo, platform_name


def _evidence(signer: Mapping[str, Any], private: Mapping[str, Any]) -> _Evidence:
  xml, ocsp, position = base64.b64decode(private["signature_xml"]), base64.b64decode(private["ocsp_response"]), signer["position"]
  entry = {
    "position": position,
    "name": signer["name"],
    "role": signer["role_label"],
    "bankid_name": _bankid_name(signer),
    "personnummer_masked": private["personnummer_masked"],
    "signed_at": signer["signed_at"],
    "signature_file": f"signatur-{position}.xml",
    "signature_sha256": sha256_hex(xml),
    "ocsp_file": f"ocsp-{position}.der",
  }
  return _Evidence(xml, ocsp, entry)


def _evidence_package(request: Mapping[str, Any], file_name: str, original: bytes, evidence: Sequence[_Evidence]) -> bytes:
  manifest = {
    "format": "accounted.signing.evidence/1",
    "signing_request_id": request["id"],
    "title": request["title"],
    "company_id": request["company_id"],
    "document": {"file_name": file_name, "sha256": request["document_sha256"], "file": "original.pdf"},
    "annual_report_version_id": request["annual_report_version_id"],
    "created_at": request["created_at"],
    "completed_at": request["completed_at"],
    "method": _SIGNING_METHOD,
    "signers": [e.entry for e in evidence],
  }
  out = io.BytesIO()
  with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as package:
    package.writestr("original.pdf", original)
    for e in evidence:
      package.writestr(e.entry["signature_file"], e.xml)
      package.writestr(e.entry["ocsp_file"], e.ocsp)
    package.writestr("manifest.json", _json(manifest))
  return out.getvalue()


def _sealed_copy_manifest(request: Mapping[str, Any], certificate: SigningCertificateData, evidence: Sequence[_Evidence], *, attached: bool) -> bytes:
  shared = ("position", "name", "role", "bankid_name", "personnummer_masked", "signed_at", "signature_sha256")
  return _json(
    {
      "format": "accounted.signing.sealed-copy/1",
      "signing_request_id": request["id"],
      "title": request["title"],
      "company": {"name": certificate.company_name, "org_number": certificate.org_number},
      "document": {"file_name": certificate.file_name, "sha256": request["document_sha256"], "attachment": "original.pdf" if attached else None},
      "annual_report_version_id": request["annual_report_version_id"],
      "created_at": request["created_at"],
      "completed_at": request["completed_at"],
      "method": _SIGNING_METHOD,
      "signers": [{**{key: e.entry[key] for key in shared}, "ocsp_sha256": sha256_hex(e.ocsp)} for e in evidence],
      "evidence": _EVIDENCE_NOTE,
    }
  )


async def _sealed_copy(
  original: bytes, request: Mapping[str, Any], certificate: SigningCertificateData, evidence: Sequence[_Evidence], log: Logger
) -> bytes | None:
  """The signed copy with its electronic seal, or None when no seal is configured or it has kept failing for too long."""
  try:
    seal = await pades_seal.load_signing_seal(log)
    if seal is None:
      return None
    attached = len(original) <= _SEALED_COPY_ORIGINAL_MAX_BYTES
    manifest = _sealed_copy_manifest(request, certificate, evidence, attached=attached)
    files = [SignedPdfAttachment("signeringsbevis.json", manifest, "application/json", "Signeringsbevis i maskinläsbar form")]
    if attached:
      description = f"Originalet som signerades: {certificate.file_name}"
      files.append(SignedPdfAttachment("original.pdf", original, "application/pdf", description))
    sealed = await seal.apply(await build_signed_pdf(original, replace(certificate, sealed_with_original=attached), files))
  except Exception:
    if time.time() * 1000 - _epoch_ms(certificate.completed_at) < _SEAL_GIVE_UP_AFTER_MS:
      raise
    log.exception("signing seal kept failing, archiving the signed copy without it", signingRequestId=request["id"])
    return None
  log.info("signed copy sealed", signingRequestId=request["id"], bytes=len(sealed))
  return sealed


async def _archive(session: AsyncSession, request: Mapping[str, Any], name: str, data: bytes, mime_type: str) -> str:
  file = {"name": name, "buffer": data, "type": mime_type}
  return str((await document_service.upload_document(session, request["created_by"], request["company_id"], file, _ARCHIVED))["id"])


async def _seal(session: AsyncSession, request_id: str, log: Logger) -> _Sealed | None:
  request = await repository.request_by_id(session, request_id)
  if request is None or request["status"] != "completed" or (request["signed_document_id"] and request["evidence_document_id"]):
    return None
  company_id = request["company_id"]
  document = await repository.document_file(session, company_id, request["document_id"])
  if document is None:
    return None
  signers = await repository.signed_signers(session, request_id)
  privates = await repository.signature_evidence(session, request_id)
  if any(not (s["id"] in privates and privates[s["id"]]["signature_xml"]) for s in signers):
    raise ValueError("A signed signer has no stored signature")

  original = await download_document_bytes(document["storage_path"], company_id)
  if not original:
    raise ValueError("Original document not in storage")
  if sha256_hex(original) != request["document_sha256"]:
    raise ValueError("Original document no longer matches the signed hash")
  page_count = await pdf_page_count(original)
  if page_count is None:
    raise ValueError("Original document does not open")

  sender = await describe_requester(session, company_id, request["created_by"])
  base_url = await brand_sender.get_base_url_for_company(company_id)
  logo, platform_name = await _certificate_brand(session, company_id, log)
  evidence = [_evidence(s, privates[s["id"]]) for s in signers]
  certificate = SigningCertificateData(
    request_id=request["id"],
    title=request["title"],
    company_name=sender.company_name,
    org_number=js_trim(await repository.company_org_number(session, company_id) or "") or None,
    logo=logo,
    requester=sender.requester,
    created_at=request["created_at"],
    completed_at=request["completed_at"] or datetime.now(UTC).isoformat(),
    file_name=document["file_name"],
    original_page_count=page_count,
    sha256=request["document_sha256"],
    signers=[
      SigningCertificateSigner(
        name=s["name"],
        role=s["role_label"],
        bankid_given_name=s["bankid_given_name"],
        bankid_surname=s["bankid_surname"],
        personnummer_masked=privates[s["id"]]["personnummer_masked"],
        signed_at=s["signed_at"],
      )
      for s in signers
    ],
    annual_report_date=stockholm_day(min(s["signed_at"] for s in signers)) if request["annual_report_version_id"] and signers else None,
    verify_url=f"{base_url}/verifiera",
    platform_name=platform_name,
    fonts=prepare_signing_fonts(),
  )
  signed = await _sealed_copy(original, request, certificate, evidence, log)
  if signed is None:
    signed = await build_signed_pdf(original, certificate)
  package = _evidence_package(request, document["file_name"], original, evidence)

  base = _slug(request["title"])
  pdf = SignedPdf(filename=f"{base}-signerad.pdf", bytes=signed)
  signed_id = await _archive(session, request, pdf.filename, signed, "application/pdf")
  evidence_id = await _archive(session, request, f"{base}-bevispaket.zip", package, "application/zip")
  if not await repository.store_sealed_copies(session, request["id"], signed_id, evidence_id):
    log.warning("signing request was sealed by another call; this seal's copies stay unreferenced in the archive", signingRequestId=request["id"])
    return None
  return _Sealed(SealedCopies(signed_id, evidence_id), request, signers, certificate, pdf)


async def seal_signing_request(session: AsyncSession, request_id: str, log: Logger) -> SealedCopies | None:
  """Seal a completed request. None when there is nothing to seal (not completed, already sealed, or another seal won the race). Raises when it
  cannot, with nothing written."""
  async with session.begin_nested():
    sealed = await _seal(session, request_id, log)
  if sealed is None:
    return None
  copies = sealed.copies
  log.info("signing request sealed", signingRequestId=request_id, signedDocumentId=copies.signed_document_id, evidenceDocumentId=copies.evidence_document_id)
  # The copies are in the archive before anyone is mailed one.
  await keep_written(session)
  try:
    await _mail_signed_copy(session, sealed, log)
  except Exception:
    log.exception("signed copy mail failed", signingRequestId=request_id)
  return copies


def signed_copy_recipients(signer_emails: Sequence[str | None], sender_email: str | None) -> list[str]:
  """The signers' addresses and the sender's, each once, case-insensitively."""
  recipients: dict[str, str] = {}
  for raw in (*signer_emails, sender_email):
    if address := js_trim(raw or ""):
      recipients.setdefault(address.lower(), address)
  return list(recipients.values())


async def _mail_signed_copy(session: AsyncSession, sealed: _Sealed, log: Logger) -> None:
  request, certificate = sealed.request, sealed.certificate
  await send_signing_completed.send_signing_completed_mail(
    session=session,
    company_id=request["company_id"],
    company_name=certificate.company_name,
    title=request["title"],
    completed_at=certificate.completed_at,
    signers=[SigningCompletedSigner(name=_bankid_name(s), role=s["role_label"], signed_at=s["signed_at"]) for s in sealed.signers],
    page_count=certificate.original_page_count,
    verify_url=certificate.verify_url,
    recipients=signed_copy_recipients([s["email"] for s in sealed.signers], await repository.user_email(session, request["created_by"])),
    pdf=sealed.pdf,
    log=log,
  )


def _epoch_ms(iso: str) -> float:
  return datetime.fromisoformat(iso).timestamp() * 1000


async def ensure_sealed(session: AsyncSession, request: Mapping[str, Any], log: Logger, now: float | None = None) -> None:
  """Seal again a completed request whose seal never landed (a failed upload, a stopped worker); `request` has id, status, completed_at,
  signed_document_id and evidence_document_id, `now` is epoch milliseconds. A failure is logged, never raised."""
  if request["status"] != "completed" or (request["signed_document_id"] and request["evidence_document_id"]) or not request["completed_at"]:
    return
  if (time.time() * 1000 if now is None else now) - _epoch_ms(request["completed_at"]) < _SEAL_RETRY_AFTER_MS:
    return
  try:
    await seal_signing_request(session, request["id"], log)
  except Exception:
    log.exception("signing request seal retry failed", signingRequestId=request["id"])
