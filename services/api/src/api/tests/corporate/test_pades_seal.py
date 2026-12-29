"""Port of src/lib/signing/__tests__/pades-seal.test.ts (10): the seal is appended to the file it is given, covers all of it, and breaks
when a byte changes; several timestamp authorities are asked in turn; and the environment decides whether there is a seal at all. The
long-lived seal is made whole here too, with an authority of the test's own, and validated by pyHanko."""

import base64
import io
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pypdfium2
import pytest
import structlog
from api.signing import pades_seal
from api.signing.pades_seal import FirstTimestampThatAnswers, HttpTimestampAuthority, load_signing_seal, seal_pdf
from api.tests.corporate.seal_fixture import TEST_SEAL_P12_BASE64, TEST_SEAL_PASSWORD, SealIntegrity, seal_integrity
from api.tests.corporate.signing_world import one_page_pdf
from asn1crypto import cms, tsp
from asn1crypto.keys import PrivateKeyInfo
from asn1crypto.x509 import Certificate
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from pyhanko.pdf_utils.reader import PdfFileReader
from pyhanko.sign.signers import SimpleSigner
from pyhanko.sign.timestamps import DummyTimeStamper, TimeStamper
from pyhanko.sign.validation import async_validate_pdf_signature
from pyhanko.sign.validation.dss import DocumentSecurityStore
from pyhanko_certvalidator import ValidationContext
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

LOG = structlog.get_logger("test.seal")
ON = {
  "SIGNING_SEAL_P12_BASE64": TEST_SEAL_P12_BASE64,
  "SIGNING_SEAL_P12_PASSWORD": TEST_SEAL_PASSWORD,
  "SIGNING_SEAL_TSA_URLS": "https://tsa-1.example, https://tsa-2.example",
}
DAY = 24 * 60 * 60 * 1000
NO_ANSWER = "timestamp authority did not answer"


@pytest.fixture(scope="module")
def pdf() -> bytes:
  return one_page_pdf("Hyresavtal mellan parterna")


@pytest.fixture(scope="module")
def signer() -> SimpleSigner:
  return SimpleSigner.load_pkcs12_data(base64.b64decode(TEST_SEAL_P12_BASE64), other_certs=[], passphrase=TEST_SEAL_PASSWORD.encode())


class Authority(TimeStamper):
  """A timestamp authority that answers `answer`, or raises it."""

  def __init__(self, answer: Any) -> None:
    super().__init__()
    self.answer, self.asked = answer, list[tuple[bytes, str]]()

  async def async_timestamp(self, message_digest: bytes, md_algorithm: str) -> cms.ContentInfo:
    self.asked.append((message_digest, md_algorithm))
    if isinstance(self.answer, Exception):
      raise self.answer
    return self.answer


def tsa(*extensions: x509.ExtensionType) -> DummyTimeStamper:
  key = rsa.generate_private_key(65537, 2048)
  name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test TSA")])
  now = datetime.now(UTC)
  builder = x509.CertificateBuilder(name, name, key.public_key(), x509.random_serial_number(), now - timedelta(days=1), now + timedelta(days=30))
  builder = builder.add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.TIME_STAMPING]), critical=True)
  usage = x509.KeyUsage(*(i == 0 for i in range(9)))
  for extension in (usage, *extensions):
    builder = builder.add_extension(extension, critical=False)
  der = serialization.Encoding.DER
  private = key.private_bytes(der, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
  return DummyTimeStamper(Certificate.load(builder.sign(key, hashes.SHA256()).public_bytes(der)), PrivateKeyInfo.load(private))


class TestSealPdf:
  async def test_appends_a_pades_signature_that_covers_the_whole_file_and_leaves_the_file_it_was_given_untouched(self, pdf: bytes, signer: Any) -> None:
    with capture_logs() as logs:
      sealed = await seal_pdf(pdf, signer=signer, timestamp_authority=None, log=LOG)
    assert len(sealed) > len(pdf)
    assert sealed[: len(pdf)] == pdf
    assert seal_integrity(sealed) == SealIntegrity(covers_whole_file=True, digest_matches=True, sub_filter="ETSI.CAdES.detached")
    # Still the same document to a reader that ignores signatures.
    assert len(pypdfium2.PdfDocument(sealed)) == 1
    assert logs == []
    signature = PdfFileReader(io.BytesIO(sealed)).embedded_signatures[0]
    assert (signature.field_name, signature.sig_object["/Reason"]) == ("Forsegling", "Försegling efter signering med BankID")

  async def test_no_longer_matches_once_a_byte_of_the_sealed_file_changes(self, pdf: bytes, signer: Any) -> None:
    tampered = bytearray(await seal_pdf(pdf, signer=signer, timestamp_authority=None, log=LOG))
    tampered[200] ^= 0x01
    integrity = seal_integrity(bytes(tampered))
    assert integrity is not None
    assert not integrity.digest_matches

  async def test_fails_sealing_nothing_when_the_timestamp_authority_gives_no_answer(self, pdf: bytes, signer: Any) -> None:
    with pytest.raises(OSError, match="tsa down"):
      await seal_pdf(pdf, signer=signer, timestamp_authority=Authority(OSError("tsa down")), log=LOG)

  async def test_the_long_lived_seal_holds_a_timestamp_the_certificates_and_a_second_timestamp_over_them(self, pdf: bytes, signer: Any) -> None:
    authority = tsa()
    with capture_logs() as logs:
      sealed = await seal_pdf(pdf, signer=signer, timestamp_authority=authority, log=LOG)
    assert sealed[: len(pdf)] == pdf
    assert logs == []
    reader = PdfFileReader(io.BytesIO(sealed))
    seal, stamp = reader.embedded_signatures
    assert (seal.sig_object["/SubFilter"], stamp.sig_object["/SubFilter"]) == ("/ETSI.CAdES.detached", "/ETSI.RFC3161")
    context = ValidationContext(trust_roots=[signer.signing_cert, authority.tsa_cert], allow_fetching=False)
    status = await async_validate_pdf_signature(seal, signer_validation_context=context)
    assert (status.intact, status.valid, status.trusted) == (True, True, True)
    assert status.timestamp_validity is not None and status.timestamp_validity.valid and status.timestamp_validity.trusted
    # The second timestamp covers the certificates stored before it.
    covered = sealed[: stamp.byte_range[2] + stamp.byte_range[3]]
    before = DocumentSecurityStore.read_dss(PdfFileReader(io.BytesIO(covered)))
    after = DocumentSecurityStore.read_dss(reader)
    for store, signatures in ((before, 1), (after, 2)):
      assert {c.dump() for c in store.load_certs()} == {signer.signing_cert.dump(), authority.tsa_cert.dump()}
      assert len(store.vri_entries) == signatures

  async def test_a_revocation_answer_that_cannot_be_fetched_only_warns(self, pdf: bytes, signer: Any) -> None:
    point = x509.DistributionPoint([x509.UniformResourceIdentifier("http://127.0.0.1:9/tsa.crl")], None, None, None)
    with capture_logs() as logs:
      sealed = await seal_pdf(pdf, signer=signer, timestamp_authority=tsa(x509.CRLDistributionPoints([point])), log=LOG)
    assert seal_integrity(sealed) is not None
    assert {entry["event"] for entry in logs} == {"signing seal made with a warning"}
    assert {entry["code"] for entry in logs} == {"REVOCATION_UNAVAILABLE"}


class TestFirstTimestampThatAnswers:
  async def test_asks_each_authority_in_turn_and_takes_the_first_answer_saying_which_ones_gave_none(self) -> None:
    token = cms.ContentInfo()
    first, second, third = Authority(RuntimeError("timeout")), Authority(token), Authority(token)
    authority = FirstTimestampThatAnswers([("https://tsa-1.example/", first), ("https://tsa-2.example/", second), ("https://tsa-3.example/", third)], LOG)
    with capture_logs() as logs:
      assert await authority.async_timestamp(bytes(32), "sha256") is token
    assert second.asked == [(bytes(32), "sha256")]
    assert third.asked == []
    assert logs == [{"event": NO_ANSWER, "log_level": "warning", "url": "https://tsa-1.example/", "error": "timeout"}]

  async def test_fails_with_the_last_authoritys_error_when_none_answers(self) -> None:
    down = [("https://tsa-1.example/", Authority(RuntimeError("timeout"))), ("https://tsa-2.example/", Authority(RuntimeError("503")))]
    with capture_logs() as logs, pytest.raises(RuntimeError, match="^503$"):
      await FirstTimestampThatAnswers(down, LOG).async_timestamp(bytes(32), "sha256")
    assert len(logs) == 2


class TestLoadSigningSeal:
  async def test_is_no_seal_while_nothing_is_set_without_a_word(self) -> None:
    with capture_logs() as logs:
      assert await load_signing_seal(LOG, {}) is None
    assert logs == []

  async def test_is_no_seal_while_the_set_is_half_filled_and_says_what_is_missing(self) -> None:
    with capture_logs() as logs:
      assert await load_signing_seal(LOG, {"SIGNING_SEAL_P12_BASE64": TEST_SEAL_P12_BASE64}) is None
    missing = ["SIGNING_SEAL_P12_PASSWORD", "SIGNING_SEAL_TSA_URLS"]
    assert logs == [{"event": "signing seal is half configured, signed copies get no seal", "log_level": "warning", "missing": missing}]

  async def test_refuses_a_certificate_file_its_password_does_not_open(self) -> None:
    with pytest.raises(ValueError, match="PKCS#12"):
      await load_signing_seal(LOG, {**ON, "SIGNING_SEAL_P12_PASSWORD": "wrong"})

  async def test_refuses_a_certificate_outside_its_validity_and_says_so_in_the_log_during_its_last_30_days(self) -> None:
    with capture_logs() as logs:
      seal = await load_signing_seal(LOG, ON)
    assert seal is not None and logs == []
    certificate = seal.certificate
    assert "CN=Test seal" in certificate.subject and "CN=Test seal" in certificate.issuer
    starts, expires = (datetime.fromisoformat(at).timestamp() * 1000 for at in (certificate.valid_from, certificate.valid_to))
    with capture_logs() as logs:
      assert await load_signing_seal(LOG, ON, expires - 10 * DAY) is not None
    assert logs == [{"event": "signing seal certificate runs out soon", "log_level": "warning", "validTo": certificate.valid_to}]
    for at in (expires, starts - DAY):
      with pytest.raises(ValueError, match="^The signing seal certificate is not valid now"):
        await load_signing_seal(LOG, ON, at)

  async def test_seals_with_the_configured_certificate_asking_the_configured_authorities_for_the_time_in_order(
    self, pdf: bytes, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    asked: list[str] = []

    async def no_network(self: HttpTimestampAuthority, req: tsp.TimeStampReq) -> tsp.TimeStampResp:
      asked.append(self.url)
      raise httpx.ConnectError("no network in tests")

    monkeypatch.setattr(HttpTimestampAuthority, "async_request_tsa_response", no_network)
    seal = await load_signing_seal(LOG, ON)
    assert seal is not None
    # No authority answers here, so the seal fails rather than going out without a trusted time.
    with capture_logs() as logs, pytest.raises(httpx.ConnectError):
      await seal.apply(pdf)
    assert asked == ["https://tsa-1.example/", "https://tsa-2.example/"]
    assert [(entry["event"], entry["url"]) for entry in logs] == [(NO_ANSWER, url) for url in asked]

  async def test_asks_an_authority_over_http(self, monkeypatch: pytest.MonkeyPatch) -> None:
    authority, requests = tsa(), list[httpx.Request]()

    async def answer(request: httpx.Request) -> httpx.Response:
      requests.append(request)
      response = await authority.async_request_tsa_response(tsp.TimeStampReq.load(request.content))
      return httpx.Response(200, content=response.dump())

    client = httpx.AsyncClient
    monkeypatch.setattr(pades_seal.httpx, "AsyncClient", lambda **options: client(transport=httpx.MockTransport(answer), **options))
    token = await HttpTimestampAuthority("https://tsa-1.example/").async_timestamp(bytes(32), "sha256")
    assert token["content"]["encap_content_info"]["content"].parsed["message_imprint"]["hashed_message"].native == bytes(32)
    assert (requests[0].method, requests[0].headers["content-type"]) == ("POST", "application/timestamp-query")
