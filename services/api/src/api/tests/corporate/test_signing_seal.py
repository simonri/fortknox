"""Ports of src/lib/signing/__tests__/seal.test.ts (22) and seal-sealed-copy.test.ts (7), on real rows and a real archive: the signed PDF is
the original, every page stamped in its bottom margin, plus the Signeringsbevis page(s); Bevispaket.zip carries the original byte for byte,
each signature and OCSP response and a manifest with the hash; both go to the archive once, and nothing is sealed from a stored file that no
longer hashes to what was signed. With a seal certificate the copy carries the original and a manifest, is sealed over all of it and says so.
The mail, the base URL and the seal's timestamp are faked. More cases than Accounted's: a file only PDFium can read, pages that share their
dictionaries, and files the original already carries."""

import base64
import io
import json
import os
import re
import zipfile
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pypdfium2
import pypdfium2.raw as pdfium_c
import pytest
import pytest_asyncio
from api.bookkeeping.documents_bucket import LocalDocumentsBucket
from api.mailer import brand_sender, send_signing_completed
from api.signing import brand, pades_seal, repository
from api.signing.brand import SigningSenderBrand
from api.signing.document import sha256_hex
from api.signing.pades_seal import seal_pdf
from api.signing.seal import SealedCopies, ensure_sealed, seal_signing_request, signed_copy_recipients
from api.signing.signed_pdf import Box, StampPlacement, stamp_placement
from api.signing.types import SIGNING_MAX_DOCUMENT_BYTES
from api.tests.annual_report.versions import ReportVersions
from api.tests.corporate.seal_fixture import TEST_SEAL_P12_BASE64, TEST_SEAL_PASSWORD, SealIntegrity, seal_integrity
from api.tests.corporate.signing_desk import OCSP, XML, Desk, open_desk
from api.tests.corporate.signing_world import BASE_URL, one_page_pdf
from api.tests.reconciliation.conftest import Recorder
from api.tests.reconciliation.conftest import bucket as bucket
from PIL import Image
from pyhanko.sign.general import SigningError
from pyhanko.sign.signers import SimpleSigner
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

COMPLETED = datetime(2026, 10, 24, 12, 30, tzinfo=UTC)
FIRST = datetime(2026, 10, 24, 12, tzinfo=UTC)
SENT = datetime(2026, 10, 23, 8, tzinfo=UTC)
SEALED_SENTENCE = "Den här filen är elektroniskt förseglad och tidsstämplad"
FULL_NUMBERS = ("199001011239", "198112189876")


def flat(value: str) -> str:
  return re.sub(r"\s+", " ", value).strip()


def pages_text(pdf: bytes) -> list[str]:
  return [flat(page.get_textpage().get_text_range()) for page in pypdfium2.PdfDocument(pdf)]


def attachments(pdf: bytes) -> list[tuple[str, bytes]]:
  document = pypdfium2.PdfDocument(pdf)
  files = [document.get_attachment(i) for i in range(document.count_attachments())]
  return [(file.get_name(), bytes(file.get_data())) for file in files]


def handmade_pdf(*pages: str, inherited: str = "/MediaBox [0 0 595.28 841.89]") -> bytes:
  """A PDF whose pages share one content stream, which leaves its graphics state changed, and take the rest from the tree's root."""
  content = b"0.5 0 0 0.5 100 100 cm BT /F1 24 Tf 40 700 Td (Avtalstext) Tj ET"
  kids = " ".join(f"{i + 5} 0 R" for i in range(len(pages)))
  objects = [
    b"<< /Type /Catalog /Pages 2 0 R >>",
    f"<< /Type /Pages /Count {len(pages)} /Kids [{kids}] /Resources << /Font << /F1 4 0 R >> /XObject {len(pages) + 5} 0 R >> {inherited} >>".encode(),
    b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content),
    b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    *(f"<< /Type /Page /Parent 2 0 R /Contents 3 0 R {page} >>".encode() for page in pages),
    b"<< >>",
  ]
  out, offsets = b"%PDF-1.4\n", list[int]()
  for number, body in enumerate(objects, start=1):
    offsets.append(len(out))
    out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
  table = b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
  size = len(objects) + 1
  xref = b"xref\n0 %d\n0000000000 65535 f \n%strailer << /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
  return out + xref % (size, table, size, len(out))


class Sealing(Desk):
  mail: Recorder

  @property
  def stamp(self) -> str:
    return f"Signerat med BankID av AA, EE · ID {self.short_id} · app.fortknox.example/verifiera"

  @property
  def short_id(self) -> str:
    return self.request_id.hex[:8].upper()

  async def original(self, pdf: bytes) -> None:
    """The document that was signed is this one."""
    self.pdf = pdf
    await self.store(pdf)
    await self.update("signing_requests", self.request_id, document_sha256=sha256_hex(pdf))

  async def seal(self) -> SealedCopies | None:
    return await seal_signing_request(self.session, str(self.request_id), self.log)

  async def archived(self) -> list[dict[str, Any]]:
    """The documents the seal wrote."""
    return [row for row in await self.rows("document_attachments", "file_name DESC") if row["id"] != self.document_id]

  async def file(self, suffix: str) -> bytes:
    (path,) = [row["storage_path"] for row in await self.archived() if row["file_name"].endswith(suffix)]
    blob, error = await self.bucket.download(path)
    assert blob is not None, error
    return blob.data

  async def signed_copy(self) -> bytes:
    assert await self.seal() is not None
    return await self.file("-signerad.pdf")

  async def package(self) -> zipfile.ZipFile:
    return zipfile.ZipFile(io.BytesIO(await self.file("-bevispaket.zip")))

  async def new_signers(self) -> None:
    for table in ("signing_signer_private", "signing_request_signers"):
      await self.sql("SET LOCAL session_replication_role = replica")
      await self.sql(f"DELETE FROM {table} WHERE company_id = :c", c=self.company_id)
      await self.sql("SET LOCAL session_replication_role = origin")

  async def nothing_archived(self) -> None:
    assert await self.archived() == []
    assert [r["signed_document_id"] for r in await self.rows("signing_requests")] == [None]
    assert self.mail.calls == []


@pytest_asyncio.fixture
async def desk(session: AsyncSession, bucket: LocalDocumentsBucket, monkeypatch: pytest.MonkeyPatch) -> Sealing:
  desk = await open_desk(Sealing(session, bucket))
  desk.mail = Recorder(2)
  monkeypatch.setattr(brand_sender, "get_base_url_for_company", Recorder(BASE_URL))
  monkeypatch.setattr(send_signing_completed, "send_signing_completed_mail", desk.mail)
  times = {"created_at": SENT, "completed_at": COMPLETED, "expires_at": SENT + timedelta(days=14)}
  await desk.request(title="Hyresavtal 2026", status="completed", **times)
  # The mask is stored with each signature and printed as stored: Anna's in the display form signatures get now (the birth date visible),
  # Erik's as one recorded before that, which keeps the mask it has.
  await desk.signed(1, "Anna Andersson", "Anna", "Andersson", FIRST, mask="19900101-XXXX", email="anna@example.se", role_label="VD")
  await desk.signed(2, "Erik E", "Erik", "Eriksson", COMPLETED, mask="XXXXXXXX-9876", xml=XML[1], ocsp=OCSP[1])
  return desk


class TestSealSigningRequest:
  async def test_archives_both_in_the_senders_name_and_points_the_request_at_them_once(self, desk: Sealing) -> None:
    with capture_logs() as logs:
      copies = await desk.seal()
    signed, evidence = await desk.archived()
    assert copies == SealedCopies(str(signed["id"]), str(evidence["id"]))
    assert [(d["file_name"], d["mime_type"], d["user_id"], d["upload_source"]) for d in (signed, evidence)] == [
      ("hyresavtal-2026-signerad.pdf", "application/pdf", desk.sender_id, "system"),
      ("hyresavtal-2026-bevispaket.zip", "application/zip", desk.sender_id, "system"),
    ]
    (request,) = await desk.rows("signing_requests")
    assert (request["signed_document_id"], request["evidence_document_id"]) == (signed["id"], evidence["id"])
    ids = {"signingRequestId": str(desk.request_id), "signedDocumentId": str(signed["id"]), "evidenceDocumentId": str(evidence["id"])}
    assert {"event": "signing request sealed", "log_level": "info", **ids} in logs
    assert await desk.seal() is None
    assert len(await desk.archived()) == 2

  async def test_the_signed_pdf_is_the_original_stamped_plus_a_signeringsbevis_with_the_masked_personnummer_only(self, desk: Sealing) -> None:
    signed = await desk.signed_copy()
    assert signed.startswith(desk.pdf)
    assert pypdfium2.PdfDocument(signed).get_metadata_value("Title") == "Hyresavtal 2026 (signerad)"
    page, evidence = pages_text(signed)
    assert "Hyresavtal mellan parterna" in page and desk.stamp in page
    for printed in (
      f"Bolaget AB Org.nr 556677-8899 Signeringsbevis ID {desk.short_id}",
      "Hyresavtal 2026 Signerat av alla (2 av 2). Slutfört 24 oktober 2026 kl. 14:30.",
      "Fil hyresavtal.pdf, 1 sida",
      "Skickat för signering 23 oktober 2026 kl. 10:00 av Karin Byråsson",
      f"Kontrollsumma (SHA-256) {sha256_hex(desk.pdf)}",
      f"Signerings-ID {desk.request_id}",
      "en avancerad elektronisk underskrift enligt eIDAS",
      "bevispaketet i Bolaget AB:s arkiv",
      f"Signeringsbevis · ID {desk.short_id} Sida 2 (2) · Signerat via Fortknox",
    ):
      assert printed in evidence
    for signer in (
      ("Anna Andersson", "VD", "ANNA ANDERSSON", "19900101-XXXX", "24 okt 2026, 14:00"),
      ("Erik E", "Undertecknare", "ERIK ERIKSSON", "XXXXXXXX-9876", "24 okt 2026, 14:30"),
    ):
      assert all(part in evidence for part in signer), evidence
    for absent in ("Signerat med BankID av", *FULL_NUMBERS, "Årsredovisningens datering", SEALED_SENTENCE):
      assert absent not in evidence

  async def test_stamps_every_original_page_whatever_its_size_and_rotation_and_only_those(self, desk: Sealing) -> None:
    sizes = ((595.28, 841.89, 0), (841.89, 595.28, 90), (297.64, 419.53, 180), (612, 792, 270))
    pdf = handmade_pdf(*(f"/MediaBox [0 0 {width} {height}] /Rotate {turn}" for width, height, turn in sizes), inherited="/Rotate 90")
    await desk.original(pdf)
    signed = await desk.signed_copy()
    pages = pages_text(signed)
    assert len(pages) == 5
    assert all("Avtalstext" in page and page.count(desk.stamp) == 1 for page in pages[:4])
    assert "Fil hyresavtal.pdf, 4 sidor" in pages[4] and "Sida 5 (5)" in pages[4]
    assert "Signerat med BankID av" not in pages[4]
    document = pypdfium2.PdfDocument(signed)
    # The certificate takes nothing from the original's page tree.
    assert document[4].get_rotation() == 0
    for index in range(4):
      image = document[index].render(scale=1).to_pil().convert("L")
      # Ink along the bottom of the page as displayed, and none along the other edges.
      width, height = image.size
      assert min(image.crop((0, height - 28, width, height)).tobytes()) < 200
      for edge in ((0, 0, width, 28), (0, 0, 10, height), (width - 10, 0, width, height)):
        assert min(image.crop(edge).tobytes()) == 255

  async def test_a_file_only_pdfium_can_read_is_written_out_whole_first(self, desk: Sealing) -> None:
    await desk.original(re.sub(rb"startxref\n\d+", b"startxref\n99999", handmade_pdf("", "")))
    page, second, evidence = pages_text(await desk.signed_copy())
    assert desk.stamp in page and desk.stamp in second and "2 sidor" in evidence

  async def test_draws_swedish_and_other_letters_as_they_are(self, desk: Sealing) -> None:
    await desk.update("signing_requests", desk.request_id, title="Årsstämma i Ödeshög, Åre & Älvdalen")
    await desk.update("companies", desk.company_id, name="Ängsbacka Fårö AB", org_number=None)
    await desk.new_signers()
    await desk.signed(1, "Åsa Öberg", "Åsa", "Öberg", FIRST, mask="19900101-XXXX", role_label="Ordförande")
    await desk.signed(2, "Łukasz Żółć", "Łukasz", "Żółć", COMPLETED, mask="19900101-XXXX")
    page, evidence = pages_text(await desk.signed_copy())
    assert f"Signerat med BankID av ÅÖ, ŁŻ · ID {desk.short_id}" in page
    for printed in ("Ängsbacka Fårö AB Signeringsbevis", "Årsstämma i Ödeshög, Åre & Älvdalen", "ÅSA ÖBERG", "Ordförande", "Łukasz Żółć", "ŁUKASZ ŻÓŁĆ"):
      assert printed in evidence
    assert "Org.nr" not in evidence and "?" not in evidence
    assert (await desk.archived())[0]["file_name"] == "arsstamma-i-odeshog-are-alvdalen-signerad.pdf"

  async def test_carries_many_signers_over_as_many_pages_as_it_takes(self, desk: Sealing) -> None:
    await desk.new_signers()
    for i in range(1, 21):
      await desk.signed(i, f"Signerare {i}", "Erik", f"Nummer{i}", COMPLETED, mask="XXXXXXXX-0000")
    pages = pages_text(await desk.signed_copy())
    evidence = pages[1:]
    assert len(evidence) > 1
    everything = " ".join(evidence) + " "
    for i in range(1, 21):
      assert f"Signerare {i} " in everything and f"ERIK NUMMER{i} " in everything
    assert "Signerat av alla (20 av 20)" in everything
    assert f"Signerat med BankID av EN, EN, EN, EN, EN, EN +14 · ID {desk.short_id}" in pages[0]
    for number, page in enumerate(evidence, start=2):
      assert f"Signeringsbevis ID {desk.short_id}" in page and f"Sida {number} ({len(pages)})" in page
    assert "Kontrollera att kopian är äkta" in evidence[-1]

  async def test_draws_the_company_logo_and_seals_without_it_when_the_lookup_fails(self, desk: Sealing, monkeypatch: pytest.MonkeyPatch) -> None:
    png = io.BytesIO()
    Image.new("RGBA", (8, 8), "#1c1b19").save(png, "PNG")
    logo_url = f"data:image/png;base64,{base64.b64encode(png.getvalue()).decode()}"
    monkeypatch.setattr(brand, "signing_sender_brand", Recorder(SigningSenderBrand(logo_url, "Byrån Ekonomi")))
    signed = await desk.signed_copy()
    assert list(pypdfium2.PdfDocument(signed)[1].get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE], max_depth=5))
    assert "Signerat via Byrån Ekonomi" in pages_text(signed)[1]

    await desk.request(title="Utan logotyp", status="completed", completed_at=COMPLETED)
    await desk.signed(1, "Anna", "Anna", "Andersson", FIRST, mask="19900101-XXXX")
    monkeypatch.setattr(brand, "signing_sender_brand", Recorder(RuntimeError("brands down")))
    with capture_logs() as logs:
      assert await desk.seal() is not None
    warning = {"companyId": str(desk.company_id), "error": "brands down", "log_level": "warning"}
    assert {"event": "signing certificate brand unavailable, sealing without it", **warning} in logs
    evidence = pages_text(await desk.file("utan-logotyp-signerad.pdf"))[1]
    assert "B Bolaget AB Org.nr 556677-8899" in evidence and "Signerat via Fortknox" in evidence

  async def test_dates_an_arsredovisning_by_its_first_signature(self, desk: Sealing) -> None:
    await desk.update("signing_requests", desk.request_id, annual_report_version_id=await ReportVersions(desk.session, desk.seeded).add())
    assert "Årsredovisningens datering 2026-10-24 (dagen för den första underskriften)" in pages_text(await desk.signed_copy())[1]

  async def test_packs_the_original_byte_for_byte_each_signature_and_ocsp_response_and_a_manifest(self, desk: Sealing) -> None:
    await desk.seal()
    package = await desk.package()
    assert sorted(package.namelist()) == ["manifest.json", "ocsp-1.der", "ocsp-2.der", "original.pdf", "signatur-1.xml", "signatur-2.xml"]
    assert package.read("original.pdf") == desk.pdf
    assert (package.read("signatur-1.xml"), package.read("signatur-2.xml")) == XML
    assert (package.read("ocsp-1.der"), package.read("ocsp-2.der")) == OCSP
    manifest = json.loads(package.read("manifest.json"))
    assert manifest == {
      "format": "accounted.signing.evidence/1",
      "signing_request_id": str(desk.request_id),
      "title": "Hyresavtal 2026",
      "company_id": str(desk.company_id),
      "document": {"file_name": "hyresavtal.pdf", "sha256": sha256_hex(desk.pdf), "file": "original.pdf"},
      "annual_report_version_id": None,
      "created_at": SENT.isoformat(),
      "completed_at": COMPLETED.isoformat(),
      "method": "BankID (TIC Identity), XML-DSig with OCSP; userNonVisibleData carries {request, signer, sha256}",
      "signers": [
        {
          "position": 1,
          "name": "Anna Andersson",
          "role": "VD",
          "bankid_name": "Anna Andersson",
          "personnummer_masked": "19900101-XXXX",
          "signed_at": FIRST.isoformat(),
          "signature_file": "signatur-1.xml",
          "signature_sha256": sha256_hex(XML[0]),
          "ocsp_file": "ocsp-1.der",
        },
        {
          "position": 2,
          "name": "Erik E",
          "role": None,
          "bankid_name": "Erik Eriksson",
          "personnummer_masked": "XXXXXXXX-9876",
          "signed_at": COMPLETED.isoformat(),
          "signature_file": "signatur-2.xml",
          "signature_sha256": sha256_hex(XML[1]),
          "ocsp_file": "ocsp-2.der",
        },
      ],
    }

  async def test_refuses_when_the_stored_original_no_longer_hashes_to_what_was_signed(self, desk: Sealing) -> None:
    await desk.store(one_page_pdf("Ett ändrat avtal"))
    with pytest.raises(ValueError, match="Original document no longer matches the signed hash"):
      await desk.seal()
    await desk.nothing_archived()

  async def test_refuses_when_the_original_is_not_in_storage(self, desk: Sealing) -> None:
    await desk.bucket.remove([desk.path])
    with pytest.raises(ValueError, match="Original document not in storage"):
      await desk.seal()
    await desk.nothing_archived()

  async def test_refuses_when_a_signed_signer_has_no_stored_signature(self, desk: Sealing) -> None:
    await desk.signed(3, "Cecilia", "Cecilia", "Carlsson", COMPLETED)
    with pytest.raises(ValueError, match="A signed signer has no stored signature"):
      await desk.seal()
    await desk.nothing_archived()

  async def test_seals_nothing_for_a_request_that_is_not_completed_or_is_gone(self, desk: Sealing) -> None:
    await desk.update("signing_requests", desk.request_id, status="open", completed_at=None)
    assert await desk.seal() is None
    assert await seal_signing_request(desk.session, str(uuid4()), desk.log) is None
    await desk.nothing_archived()

  async def test_another_seal_that_won_the_race_leaves_these_copies_unreferenced_and_mails_nothing(
    self, desk: Sealing, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    store, theirs = repository.store_sealed_copies, (uuid4(), uuid4())

    async def late(session: AsyncSession, *args: Any) -> bool:
      await desk.update("signing_requests", desk.request_id, signed_document_id=theirs[0], evidence_document_id=theirs[1])
      return await store(session, *args)

    monkeypatch.setattr(repository, "store_sealed_copies", late)
    with capture_logs() as logs:
      assert await desk.seal() is None
    assert len(await desk.archived()) == 2
    assert [(r["signed_document_id"], r["evidence_document_id"]) for r in await desk.rows("signing_requests")] == [theirs]
    assert [e["signingRequestId"] for e in logs if "sealed by another call" in e["event"]] == [str(desk.request_id)]
    assert desk.mail.calls == []

  async def test_mails_the_signed_pdf_never_the_evidence_package_to_each_signer_with_an_address_and_the_sender(self, desk: Sealing) -> None:
    signed = await desk.signed_copy()
    ((_, sent),) = desk.mail.calls
    expected = {
      "company_id": str(desk.company_id),
      "company_name": "Bolaget AB",
      "title": "Hyresavtal 2026",
      "completed_at": COMPLETED.isoformat(),
      "page_count": 1,
      "verify_url": f"{BASE_URL}/verifiera",
      "recipients": ["anna@example.se", "Karin@Byran.se"],
    }
    assert {key: sent[key] for key in expected} == expected
    assert [(s.name, s.role, s.signed_at) for s in sent["signers"]] == [
      ("Anna Andersson", "VD", FIRST.isoformat()),
      ("Erik Eriksson", None, COMPLETED.isoformat()),
    ]
    assert (sent["pdf"].filename, sent["pdf"].bytes) == ("hyresavtal-2026-signerad.pdf", signed)

  async def test_prints_where_a_copy_is_checked(self, desk: Sealing) -> None:
    evidence = pages_text(await desk.signed_copy())[1]
    assert "Kontrollera att kopian är äkta Ladda upp filen på app.fortknox.example/verifiera." in evidence

  async def test_keeps_the_seal_when_the_mail_fails_and_only_logs_it(self, desk: Sealing) -> None:
    desk.mail.result = RuntimeError("smtp down")
    with capture_logs() as logs:
      assert await desk.seal() is not None
    assert [e["signingRequestId"] for e in logs if e["event"] == "signed copy mail failed"] == [str(desk.request_id)]
    assert (await desk.rows("signing_requests"))[0]["signed_document_id"] is not None


class TestWithASealCertificate:
  @pytest_asyncio.fixture(autouse=True)
  async def certificate(self, desk: Sealing, monkeypatch: pytest.MonkeyPatch) -> None:
    """The bare signature: a timestamp needs an authority on the network. The last signature was a minute ago."""
    self.signer = SimpleSigner.load_pkcs12_data(base64.b64decode(TEST_SEAL_P12_BASE64), other_certs=[], passphrase=TEST_SEAL_PASSWORD.encode())

    async def apply(pdf: bytes) -> bytes:
      return await seal_pdf(pdf, signer=self.signer, timestamp_authority=None, log=desk.log)

    self.load = Recorder(SimpleNamespace(apply=apply))
    monkeypatch.setattr(pades_seal, "load_signing_seal", self.load)
    await self.completed(desk, timedelta(minutes=1))

  async def completed(self, desk: Sealing, ago: timedelta) -> None:
    await desk.update("signing_requests", desk.request_id, completed_at=datetime.now(UTC).replace(microsecond=0) - ago)

  async def test_seals_the_copy_over_all_of_it_with_the_original_attached_byte_for_byte_and_says_so(self, desk: Sealing) -> None:
    with capture_logs() as logs:
      signed = await desk.signed_copy()
    assert seal_integrity(signed) == SealIntegrity(covers_whole_file=True, digest_matches=True, sub_filter="ETSI.CAdES.detached")
    files = dict(attachments(signed))
    assert sorted(files) == ["original.pdf", "signeringsbevis.json"]
    assert files["original.pdf"] == desk.pdf
    evidence = pages_text(signed)[-1]
    assert f"{SEALED_SENTENCE}: en PDF-läsare visar om något har ändrats efter förseglingen. Originalfilen ligger med som bilaga." in evidence
    assert "bevispaketet i Bolaget AB:s arkiv" in evidence
    assert {"event": "signed copy sealed", "log_level": "info", "signingRequestId": str(desk.request_id), "bytes": len(signed)} in logs

  async def test_the_manifest_names_each_signature_by_its_fingerprint_and_carries_no_signature_or_full_personnummer(self, desk: Sealing) -> None:
    signed = await desk.signed_copy()
    files = attachments(signed)
    manifest = json.loads(dict(files)["signeringsbevis.json"])
    assert "evidence package" in manifest.pop("evidence") and "BankID" in manifest.pop("method")
    (request,) = await desk.rows("signing_requests")
    assert manifest == {
      "format": "accounted.signing.sealed-copy/1",
      "signing_request_id": str(desk.request_id),
      "title": "Hyresavtal 2026",
      "company": {"name": "Bolaget AB", "org_number": "5566778899"},
      "document": {"file_name": "hyresavtal.pdf", "sha256": sha256_hex(desk.pdf), "attachment": "original.pdf"},
      "annual_report_version_id": None,
      "created_at": SENT.isoformat(),
      "completed_at": request["completed_at"].astimezone(UTC).isoformat(),
      "signers": [
        {
          "position": 1,
          "name": "Anna Andersson",
          "role": "VD",
          "bankid_name": "Anna Andersson",
          "personnummer_masked": "19900101-XXXX",
          "signed_at": FIRST.isoformat(),
          "signature_sha256": sha256_hex(XML[0]),
          "ocsp_sha256": sha256_hex(OCSP[0]),
        },
        {
          "position": 2,
          "name": "Erik E",
          "role": None,
          "bankid_name": "Erik Eriksson",
          "personnummer_masked": "XXXXXXXX-9876",
          "signed_at": COMPLETED.isoformat(),
          "signature_sha256": sha256_hex(XML[1]),
          "ocsp_sha256": sha256_hex(OCSP[1]),
        },
      ],
    }
    everything = b"".join([signed, *(data for _, data in files), " ".join(pages_text(signed)).encode()])
    for secret in (*FULL_NUMBERS, "<Signature>"):
      assert secret.encode() not in everything
    package = await desk.package()
    assert sorted(package.namelist()) == ["manifest.json", "ocsp-1.der", "ocsp-2.der", "original.pdf", "signatur-1.xml", "signatur-2.xml"]

  async def test_leaves_an_original_over_half_the_largest_signable_pdf_out_of_the_copy(self, desk: Sealing) -> None:
    # A comment no reader looks at, of bytes that do not compress.
    padding = b"%" + os.urandom(SIGNING_MAX_DOCUMENT_BYTES // 2 + 200_000).translate(None, b"\r\n") + b"\n"
    pdf = one_page_pdf("Hyresavtal mellan parterna")
    large = pdf + padding + pdf[pdf.rindex(b"startxref") :]
    assert len(large) > SIGNING_MAX_DOCUMENT_BYTES / 2
    await desk.original(large)
    signed = await desk.signed_copy()
    integrity = seal_integrity(signed)
    assert integrity is not None and integrity.covers_whole_file and integrity.digest_matches
    ((name, manifest),) = attachments(signed)
    assert name == "signeringsbevis.json"
    assert json.loads(manifest)["document"] == {"file_name": "hyresavtal.pdf", "sha256": sha256_hex(large), "attachment": None}
    evidence = pages_text(signed)[-1]
    assert SEALED_SENTENCE in evidence and "Originalfilen ligger med som bilaga" not in evidence

  async def test_keeps_the_files_the_original_carries(self, desk: Sealing) -> None:
    document, out = pypdfium2.PdfDocument(desk.pdf), io.BytesIO()
    document.new_attachment("bilaga.txt").set_data(b"Bilaga till avtalet")
    document.save(out)
    await desk.original(out.getvalue())
    files = dict(attachments(await desk.signed_copy()))
    assert sorted(files) == ["bilaga.txt", "original.pdf", "signeringsbevis.json"]
    assert (files["bilaga.txt"], files["original.pdf"]) == (b"Bilaga till avtalet", desk.pdf)

  async def test_an_original_that_carries_this_seal_already_is_archived_without_a_second_one(self, desk: Sealing) -> None:
    """Accounted's sealer refuses a field that is signed, too."""
    await desk.original(await desk.signed_copy())
    await desk.request(title="Igen", document_sha256=sha256_hex(desk.pdf), status="completed", completed_at=datetime.now(UTC) - timedelta(minutes=1))
    await desk.signed(1, "Anna", "Anna", "Andersson", FIRST, mask="19900101-XXXX")
    with pytest.raises(SigningError, match="filled already"):
      await desk.seal()
    await self.completed(desk, timedelta(minutes=16))
    assert await desk.seal() is not None
    assert SEALED_SENTENCE not in pages_text(await desk.file("igen-signerad.pdf"))[-1]

  async def test_mails_the_sealed_copy_the_same_bytes_it_archives(self, desk: Sealing) -> None:
    signed = await desk.signed_copy()
    ((_, sent),) = desk.mail.calls
    assert (sent["pdf"].bytes, sent["page_count"]) == (signed, 1)

  async def test_holds_the_copy_back_when_the_seal_fails_soon_after_the_last_signature(self, desk: Sealing) -> None:
    self.load.result = SimpleNamespace(apply=Recorder(RuntimeError("tsa down")))
    with pytest.raises(RuntimeError, match="tsa down"):
      await desk.seal()
    await desk.nothing_archived()

  async def test_archives_the_copy_without_a_seal_once_it_has_kept_failing_for_a_quarter_of_an_hour(self, desk: Sealing) -> None:
    await self.completed(desk, timedelta(minutes=16))
    self.load.result = RuntimeError("certificate file does not open")
    with capture_logs() as logs:
      signed = await desk.signed_copy()
    (failure,) = [e for e in logs if e["log_level"] == "error"]
    assert failure["event"] == "signing seal kept failing, archiving the signed copy without it"
    assert failure["signingRequestId"] == str(desk.request_id)
    assert seal_integrity(signed) is None and attachments(signed) == []
    assert SEALED_SENTENCE not in pages_text(signed)[-1]

  async def test_makes_the_plain_signed_copy_while_no_seal_is_configured(self, desk: Sealing) -> None:
    self.load.result = None
    with capture_logs() as logs:
      signed = await desk.signed_copy()
    assert seal_integrity(signed) is None and attachments(signed) == []
    assert SEALED_SENTENCE not in pages_text(signed)[-1]
    assert "signed copy sealed" not in [e["event"] for e in logs]


async def test_recipients_names_each_address_once_whatever_its_case_skipping_signers_without_one() -> None:
  signers = ["anna@example.se", None, " ANNA@example.se ", "erik@example.se"]
  assert signed_copy_recipients(signers, "erik@EXAMPLE.se") == ["anna@example.se", "erik@example.se"]
  assert signed_copy_recipients([None], None) == []


class TestEnsureSealed:
  NOW = (COMPLETED + timedelta(minutes=3)).timestamp() * 1000

  def request(self, desk: Sealing, **changes: Any) -> dict[str, Any]:
    row = {"id": str(desk.request_id), "status": "completed", "completed_at": COMPLETED.isoformat()}
    return {**row, "signed_document_id": None, "evidence_document_id": None, **changes}

  async def test_leaves_alone_a_request_not_completed_already_sealed_or_completed_under_two_minutes_ago(self, desk: Sealing) -> None:
    for changes in ({"status": "open"}, {"signed_document_id": "a", "evidence_document_id": "b"}, {"completed_at": None}):
      await ensure_sealed(desk.session, self.request(desk, **changes), desk.log, self.NOW)
    await ensure_sealed(desk.session, self.request(desk), desk.log, self.NOW - 2 * 60 * 1000)
    await desk.nothing_archived()

  async def test_seals_again_a_completed_request_whose_seal_never_landed_and_only_logs_a_failure(self, desk: Sealing) -> None:
    await desk.bucket.remove([desk.path])
    with capture_logs() as logs:
      await ensure_sealed(desk.session, self.request(desk), desk.log, self.NOW)
    assert [e["signingRequestId"] for e in logs if e["event"] == "signing request seal retry failed"] == [str(desk.request_id)]
    await desk.nothing_archived()
    await desk.store(desk.pdf)
    await ensure_sealed(desk.session, self.request(desk), desk.log, self.NOW)
    assert len(await desk.archived()) == 2


class TestStampPlacement:
  A4 = Box(0, 0, 595.28, 841.89)

  async def test_lays_the_strip_along_the_bottom_edge_of_the_page_as_displayed(self) -> None:
    assert stamp_placement(self.A4, 0) == StampPlacement(595.28, 1, 0, 14, 0)
    # Shown turned a quarter clockwise: the right edge is the bottom, the strip runs up it.
    assert stamp_placement(self.A4, 90) == StampPlacement(841.89, 1, 595.28 - 14, 0, 90)
    assert stamp_placement(self.A4, 180) == StampPlacement(595.28, 1, 595.28, 841.89 - 14, 180)
    assert stamp_placement(self.A4, 270) == StampPlacement(841.89, 1, 14, 841.89, 270)

  async def test_reads_any_multiple_of_90_and_follows_a_crop_box_off_the_origin(self) -> None:
    assert (stamp_placement(self.A4, -90).rotate, stamp_placement(self.A4, 450).rotate) == (270, 90)
    assert stamp_placement(Box(20, 30, 500, 700), 0) == StampPlacement(500, 1, 20, 44, 0)

  async def test_scales_the_strip_down_on_a_page_narrower_than_the_smallest_strip(self) -> None:
    assert stamp_placement(Box(0, 0, 200, 300), 0) == StampPlacement(400, 0.5, 0, 7, 0)
