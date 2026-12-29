"""The electronic seal on a signed copy (port of src/lib/signing/pades-seal.ts, @libpdf/core -> pyHanko): a PAdES signature (ETSI EN
319 142-1, baseline B-LTA) made with the platform's seal certificate over the whole file, so the copy proves itself in any PDF reader, to
anyone, without asking us (verify.py needs our database; the seal does not).

  - The signature covers every byte: the stamped pages, the Signeringsbevis and the files seal.py attaches (the original that was signed
    and a manifest with each BankID signature's fingerprint).
  - A timestamp from an RFC 3161 authority fixes when it was sealed.
  - The certificates and their revocation answers are stored in the file and a second timestamp covers them, so the seal can still be
    checked after its certificate has expired.

The seal is appended as incremental updates: nothing of the copy is rewritten, and a seal that would is refused.

The seal says "this is the copy Fortknox made when everyone had signed, unchanged since". It is not anyone's signature: those are the
BankID signatures, which stay in the evidence package (they carry each signer's full personnummer).

Off until SIGNING_SEAL_* is set (api.common.switches.signing_seal). The certificate comes as a PKCS#12 file today; a certificate whose key
lives with its issuer (a remote seal) is another Signer behind the same load_signing_seal."""

import base64
import io
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final

import httpx
from asn1crypto import cms, crl, ocsp, tsp, x509
from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
from pyhanko.pdf_utils.reader import PdfFileReader
from pyhanko.sign.fields import SigSeedSubFilter
from pyhanko.sign.signers import PdfSignatureMetadata, PdfSigner, PdfTimeStamper, Signer, SimpleSigner
from pyhanko.sign.timestamps import TimeStamper
from pyhanko.sign.validation.dss import DocumentSecurityStore
from pyhanko.sign.validation.generic_cms import extract_certs_for_validation
from pyhanko.sign.validation.pdf_embedded import extract_contents
from pyhanko_certvalidator.authority import AuthorityWithCert
from pyhanko_certvalidator.fetchers import Fetchers
from pyhanko_certvalidator.fetchers.aiohttp_fetchers import AIOHttpFetcherBackend
from pyhanko_certvalidator.registry import SimpleCertificateStore

from api.common.switches._env import Env
from api.common.switches.signing_seal import signing_seal_config
from api.logging import Logger

# The signature field's name in the file.
_SEAL_FIELD: Final = "Forsegling"
# What a PDF reader shows as the reason for the signature.
_SEAL_REASON: Final = "Försegling efter signering med BankID"
# Room reserved for a signature or a timestamp, in hex digits: 32 KB for the certificate with its chain and the timestamp token with the
# authority's chain.
_RESERVED_HEX_DIGITS: Final = 2 * 32 * 1024
_DIGEST: Final = "sha256"
_TIMESTAMP_TIMEOUT_SECONDS: Final = 15
_REVOCATION_TIMEOUT_SECONDS: Final = 10
_LONGEST_CHAIN: Final = 10
# From this long before the certificate runs out, every seal says so in the log.
_EXPIRY_NOTICE_MS: Final = 30 * 24 * 60 * 60 * 1000


@dataclass(frozen=True, slots=True)
class SealCertificate:
  """Whose seal it is and how long the certificate lasts."""

  subject: str
  issuer: str
  valid_from: str
  valid_to: str


@dataclass(frozen=True, slots=True)
class SigningSeal:
  certificate: SealCertificate
  signer: Signer = field(repr=False)
  timestamp_authority: TimeStamper
  log: Logger

  async def apply(self, pdf: bytes) -> bytes:
    """The same file with the seal appended."""
    return await seal_pdf(pdf, signer=self.signer, timestamp_authority=self.timestamp_authority, log=self.log)


class HttpTimestampAuthority(TimeStamper):
  """An RFC 3161 authority over HTTP."""

  def __init__(self, url: str) -> None:
    super().__init__()
    self.url = url

  async def async_request_tsa_response(self, req: tsp.TimeStampReq) -> tsp.TimeStampResp:
    async with httpx.AsyncClient(timeout=_TIMESTAMP_TIMEOUT_SECONDS, follow_redirects=True) as client:
      headers = {"Content-Type": "application/timestamp-query", "Accept": "application/timestamp-reply"}
      answer = await client.post(self.url, content=req.dump(), headers=headers)
    answer.raise_for_status()
    return tsp.TimeStampResp.load(answer.content)


class FirstTimestampThatAnswers(TimeStamper):
  """One authority out of several ((url, authority) each): each is asked in turn until one answers."""

  def __init__(self, authorities: Sequence[tuple[str, TimeStamper]], log: Logger) -> None:
    super().__init__()
    self.authorities = authorities
    self.log = log

  async def async_timestamp(self, message_digest: bytes, md_algorithm: str) -> cms.ContentInfo:
    last: Exception = RuntimeError("No timestamp authority is configured")
    for url, authority in self.authorities:
      try:
        return await authority.async_timestamp(message_digest, md_algorithm)
      except Exception as e:
        last = e
        self.log.warning("timestamp authority did not answer", url=url, error=str(e))
    raise last


async def seal_pdf(pdf: bytes, *, signer: Signer, timestamp_authority: TimeStamper | None, log: Logger) -> bytes:
  """Seal a PDF. With a timestamp authority the seal is long-lived (B-LTA); without one it is the bare signature (B-B), which only the
  tests ask for."""
  metadata = PdfSignatureMetadata(field_name=_SEAL_FIELD, reason=_SEAL_REASON, md_algorithm=_DIGEST, subfilter=SigSeedSubFilter.PADES)
  out = io.BytesIO()
  await PdfSigner(metadata, signer, timestamper=timestamp_authority).async_sign_pdf(_appending_to(pdf), bytes_reserved=_RESERVED_HEX_DIGITS, output=out)
  if timestamp_authority is not None:
    async with AIOHttpFetcherBackend(per_request_timeout=_REVOCATION_TIMEOUT_SECONDS) as fetchers:
      await _store_validation_data(out, fetchers, log)
      timestamped = io.BytesIO()
      stamper = PdfTimeStamper(timestamp_authority)
      await stamper.async_timestamp_pdf(_appending_to(out.getvalue()), _DIGEST, bytes_reserved=_RESERVED_HEX_DIGITS, output=timestamped)
      await _store_validation_data(timestamped, fetchers, log)
    out = timestamped
  sealed = out.getvalue()
  if len(sealed) <= len(pdf) or not sealed.startswith(pdf):
    raise RuntimeError("The seal rewrote the signed copy instead of appending to it")
  return sealed


def _appending_to(pdf: bytes) -> IncrementalPdfFileWriter:
  return IncrementalPdfFileWriter(io.BytesIO(pdf), strict=False)


@dataclass(slots=True)
class _ValidationData:
  certs: list[x509.Certificate] = field(default_factory=list)
  ocsps: list[ocsp.OCSPResponse] = field(default_factory=list)
  crls: list[crl.CertificateList] = field(default_factory=list)


async def _store_validation_data(pdf: io.BytesIO, fetchers: Fetchers, log: Logger) -> None:
  """Store what checks the file's last signature or timestamp in the file: the certificates and their revocation answers, those of a
  timestamp inside the signature included. A certificate whose revocation answer could not be fetched still seals; the file then leans on
  its timestamp alone."""
  last = PdfFileReader(pdf, strict=False).embedded_signatures[-1]
  data = _ValidationData()
  await _gather(last.signed_data, data, fetchers, log)
  for attribute in last.signer_info["unsigned_attrs"]:
    if attribute["type"].native == "signature_time_stamp_token":
      await _gather(attribute["values"][0]["content"], data, fetchers, log)
  DocumentSecurityStore.add_dss(pdf, extract_contents(last.sig_object), certs=data.certs, ocsps=data.ocsps, crls=data.crls, strict=False)


async def _gather(signed_data: cms.SignedData, data: _ValidationData, fetchers: Fetchers, log: Logger) -> None:
  embedded = extract_certs_for_validation(signed_data)
  chain = await _certificate_chain(embedded.signer_cert, embedded.other_certs, fetchers, log)
  data.certs += chain
  for cert, issuer in zip(chain, [*chain[1:], None], strict=True):
    answer = await _ocsp_answer(cert, issuer, fetchers) if issuer is not None else None
    if answer is not None:
      data.ocsps.append(answer)
      data.certs += [responder.chosen for responder in answer.basic_ocsp_response["certs"] or []]
      continue
    try:
      crls = await fetchers.crl_fetcher.fetch(cert, use_deltas=False)
    except Exception:
      crls = []
    data.crls += crls
    if not crls and (cert.ocsp_urls or cert.crl_distribution_points):
      log.warning("signing seal made with a warning", code="REVOCATION_UNAVAILABLE", certificate=cert.subject.human_friendly)


async def _ocsp_answer(cert: x509.Certificate, issuer: x509.Certificate, fetchers: Fetchers) -> ocsp.OCSPResponse | None:
  try:
    return await fetchers.ocsp_fetcher.fetch(cert, AuthorityWithCert(issuer))
  except Exception:
    return None


async def _certificate_chain(cert: x509.Certificate, known: Sequence[x509.Certificate], fetchers: Fetchers, log: Logger) -> list[x509.Certificate]:
  """The certificate and its issuers up to the root; an issuer that is not `known` is fetched from where the certificate says it is."""
  chain = [cert]
  while not chain[-1].self_issued and len(chain) < _LONGEST_CHAIN:
    child = chain[-1]
    issuer = next((c for c in known if c.subject == child.issuer), None) or await _fetched_issuer(child, fetchers)
    if issuer is None:
      log.warning("signing seal made with a warning", code="CHAIN_INCOMPLETE", certificate=child.subject.human_friendly)
      break
    chain.append(issuer)
  return chain


async def _fetched_issuer(cert: x509.Certificate, fetchers: Fetchers) -> x509.Certificate | None:
  try:
    async for issuer in fetchers.cert_fetcher.fetch_cert_issuers(cert):
      if issuer.subject == cert.issuer:
        return issuer
  except Exception:
    return None
  return None


async def load_signing_seal(log: Logger, env: Env | None = None, now: float | None = None) -> SigningSeal | None:
  """The seal the environment configures, or None when there is none (unset, or half set and said so). A certificate outside its validity at
  `now` (epoch milliseconds) is refused: the library would sign with it all the same, and every reader would then reject the seal."""
  config = signing_seal_config(env)
  if config["state"] == "off":
    return None
  if config["state"] == "incomplete":
    log.warning("signing seal is half configured, signed copies get no seal", missing=config["missing"])
    return None
  signer = SimpleSigner.load_pkcs12_data(base64.b64decode(config["p12Base64"]), other_certs=[], passphrase=config["password"].encode())
  x509_cert = signer.signing_cert
  certificate = SealCertificate(
    subject=_name(x509_cert.subject), issuer=_name(x509_cert.issuer), valid_from=_iso(x509_cert.not_valid_before), valid_to=_iso(x509_cert.not_valid_after)
  )
  at = datetime.fromtimestamp((time.time() * 1000 if now is None else now) / 1000, UTC)
  if at < x509_cert.not_valid_before or at >= x509_cert.not_valid_after:
    raise ValueError(f"The signing seal certificate is not valid now (valid {certificate.valid_from} to {certificate.valid_to})")
  if (x509_cert.not_valid_after - at).total_seconds() * 1000 < _EXPIRY_NOTICE_MS:
    log.warning("signing seal certificate runs out soon", validTo=certificate.valid_to)

  # An issuer certificate the file leaves out is fetched, so the seal carries its whole chain.
  async with AIOHttpFetcherBackend(per_request_timeout=_REVOCATION_TIMEOUT_SECONDS) as fetchers:
    issuers = (await _certificate_chain(x509_cert, list(signer.cert_registry), fetchers, log))[1:]
  registry = SimpleCertificateStore()
  registry.register_multiple(issuers)
  whole = SimpleSigner(signing_cert=x509_cert, signing_key=signer.signing_key, cert_registry=registry)
  authority = FirstTimestampThatAnswers([(url, HttpTimestampAuthority(url)) for url in config["timestampUrls"]], log)
  return SigningSeal(certificate, whole, authority, log)


_SHORT_NAMES: Final = {
  "country_name": "C",
  "state_or_province_name": "ST",
  "locality_name": "L",
  "organization_name": "O",
  "organizational_unit_name": "OU",
  "common_name": "CN",
  "serial_number": "serialNumber",
}


def _name(name: x509.Name) -> str:
  parts = [part for rdn in name.chosen for part in rdn]
  return ", ".join(f"{_SHORT_NAMES.get(part['type'].native, part['type'].native)}={part['value'].native}" for part in parts)


def _iso(at: datetime) -> str:
  return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
