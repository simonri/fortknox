"""Port of src/lib/core/documents/__tests__/storage-key.test.ts (24 cases) against api.bookkeeping.storage_key."""

import pytest
from api.bookkeeping import documents_bucket as bucket_module
from api.bookkeeping.documents_bucket import StoredBlob
from api.bookkeeping.storage_key import document_storage_path_candidates as candidates
from api.bookkeeping.storage_key import (
  download_company_folder_object,
  download_document_object,
  is_company_folder_document_key,
  is_document_key_of_company,
  is_plain_storage_key,
  legacy_source_of_document_key,
  sign_document_object,
)
from api.tests.bookkeeping.documents_fakes import FakeBucket
from api.tests.bookkeeping.documents_fakes import bucket_fixture as bucket_fixture

COMPANY = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
USER = "33333333-3333-4333-8333-333333333333"
OTHER_USER = "44444444-4444-4444-8444-444444444444"
SCOPED = f"documents/{COMPANY}/{USER}/1767000000000_kvitto.pdf"
LEGACY = f"documents/{USER}/1767000000000_kvitto.pdf"
OTHER_COMPANY = f"documents/{OTHER}/{OTHER_USER}/1767000000000_faktura.pdf"


class TestIsDocumentKeyOfCompany:
  def test_follows_a_key_in_the_company_folder_at_any_depth(self) -> None:
    assert is_document_key_of_company(SCOPED, COMPANY)
    assert is_document_key_of_company(f"documents/{COMPANY}/arrivals/a1/mail.eml", COMPANY)
    assert is_document_key_of_company(f"documents/{COMPANY}/1767000000000_kvitto.pdf", COMPANY)

  def test_follows_a_legacy_uploader_key_one_folder_deep(self) -> None:
    assert is_document_key_of_company(LEGACY, COMPANY)

  def test_does_not_follow_a_key_in_another_company_folder(self) -> None:
    assert not is_document_key_of_company(OTHER_COMPANY, COMPANY)
    # The company's id one folder down does not make another company's folder its own.
    assert not is_document_key_of_company(f"documents/{OTHER}/{COMPANY}/1767000000000_faktura.pdf", COMPANY)

  def test_does_not_follow_a_key_outside_the_documents_root_or_without_a_company(self) -> None:
    assert not is_document_key_of_company(f"{USER}/{COMPANY}/inbox/kvitto.pdf", COMPANY)
    assert not is_document_key_of_company(f"previews/{COMPANY}/doc-v1.jpg", COMPANY)
    assert not is_document_key_of_company(f"documents/{COMPANY}", COMPANY)
    assert not is_document_key_of_company(SCOPED, None)
    assert not is_document_key_of_company(None, COMPANY)
    assert not is_document_key_of_company("", COMPANY)

  def test_does_not_follow_a_key_with_an_empty_dot_or_dot_dot_part_or_a_character_a_url_reads_differently(self) -> None:
    for key in [
      f"documents/{COMPANY}/../{OTHER}/{OTHER_USER}/1767000000000_faktura.pdf",
      f"documents/{COMPANY}/./1767000000000_kvitto.pdf",
      f"documents/{COMPANY}//1767000000000_kvitto.pdf",
      f"documents/{COMPANY}/",
      f"/documents/{COMPANY}/1767000000000_kvitto.pdf",
      f"documents/{COMPANY}/%2e%2e/{OTHER}/1767000000000_faktura.pdf",
      f"documents/{COMPANY}/..\\{OTHER}/1767000000000_faktura.pdf",
      f"documents/{COMPANY}/kvitto.pdf?download=1",
      f"documents/{COMPANY}/kvitto.pdf#x",
      f"documents/{COMPANY}/.\n./{OTHER}/1767000000000_faktura.pdf",
      f"documents/../{OTHER}/1767000000000_faktura.pdf",
    ]:
      assert not is_document_key_of_company(key, COMPANY), key


class TestCompanyIdsWrittenInCapitals:
  def test_reads_a_company_id_in_either_case_as_the_same_company(self) -> None:
    upper = COMPANY.upper()
    assert is_document_key_of_company(SCOPED, upper)
    assert is_document_key_of_company(f"documents/{upper}/{USER}/1767000000000_kvitto.pdf", COMPANY)
    assert candidates(SCOPED, upper) == [SCOPED]

  def test_derives_the_company_scoped_copy_of_a_legacy_key_in_lower_case_as_uploads_write_it(self) -> None:
    assert candidates(LEGACY, COMPANY.upper()) == [LEGACY, SCOPED]


class TestIsPlainStorageKey:
  def test_takes_a_key_as_uploads_write_it_in_any_bucket(self) -> None:
    assert is_plain_storage_key(SCOPED)
    assert is_plain_storage_key(f"{COMPANY}/sie-originals/{'a' * 64}.se")
    assert is_plain_storage_key("documents/user-1/kvitto mars, 2026.pdf")

  def test_refuses_a_key_with_an_empty_dot_or_dot_dot_part_or_a_character_a_url_reads_differently(self) -> None:
    for key in [
      f"{COMPANY}/../../documents/{OTHER}/x.pdf",
      f"{COMPANY}/./x.se",
      f"{COMPANY}//x.se",
      f"/{COMPANY}/x.se",
      f"{COMPANY}/x.se?a",
      f"{COMPANY}/x.se#a",
      f"{COMPANY}/%2e%2e/x.se",
      f"{COMPANY}\\x.se",
      "",
      None,
    ]:
      assert not is_plain_storage_key(key), str(key)


class TestDocumentStoragePathCandidates:
  def test_lists_the_stored_pointer_first_then_the_company_scoped_copy_of_a_legacy_key(self) -> None:
    assert candidates(LEGACY, COMPANY) == [LEGACY, f"documents/{COMPANY}/{USER}/1767000000000_kvitto.pdf"]

  def test_offers_no_other_key_for_a_company_scoped_pointer(self) -> None:
    assert candidates(SCOPED, COMPANY) == [SCOPED]

  def test_offers_only_the_stored_key_for_a_key_in_the_company_folder_however_deep(self) -> None:
    nested = f"documents/{COMPANY}/{OTHER}/{OTHER_USER}/1767000000000_faktura.pdf"
    assert candidates(nested, COMPANY) == [nested]

  def test_offers_nothing_for_a_key_outside_the_company_or_without_a_company(self) -> None:
    assert candidates(OTHER_COMPANY, COMPANY) == []
    assert candidates(f"{USER}/audit-packages/1_archive.zip", COMPANY) == []
    assert candidates(LEGACY, None) == []


class TestIsCompanyFolderDocumentKey:
  def test_takes_the_company_folder_only_never_a_legacy_key(self) -> None:
    assert is_company_folder_document_key(SCOPED, COMPANY) is True
    assert is_company_folder_document_key(LEGACY, COMPANY) is False
    assert is_company_folder_document_key(OTHER_COMPANY, COMPANY) is False
    assert is_company_folder_document_key(f"documents/{COMPANY}/../{OTHER}/x.pdf", COMPANY) is False

  def test_reads_a_company_id_written_in_capitals_as_the_same_company(self) -> None:
    assert is_company_folder_document_key(SCOPED, COMPANY.upper()) is True


class TestLegacySourceOfDocumentKey:
  def test_gives_the_legacy_key_a_repointed_row_was_copied_from_the_row_users_own_folder_one_level(self) -> None:
    assert legacy_source_of_document_key(SCOPED, COMPANY, USER) == LEGACY

  def test_gives_nothing_for_any_other_key(self) -> None:
    assert legacy_source_of_document_key(SCOPED, COMPANY, OTHER_USER) is None
    assert legacy_source_of_document_key(LEGACY, COMPANY, USER) is None
    assert legacy_source_of_document_key(OTHER_COMPANY, COMPANY, OTHER_USER) is None
    assert legacy_source_of_document_key(f"documents/{COMPANY}/{USER}/inbox/1_kvitto.pdf", COMPANY, USER) is None
    assert legacy_source_of_document_key(SCOPED, COMPANY, None) is None


class TestDownloadDocumentObject:
  @pytest.mark.asyncio
  async def test_falls_back_to_the_company_scoped_copy_of_a_legacy_key(self, bucket: FakeBucket) -> None:
    bucket.objects[SCOPED] = StoredBlob(b"%PDF")
    result = await download_document_object(LEGACY, COMPANY)
    assert (result.resolved_path, result.data, result.errors) == (SCOPED, b"%PDF", ())
    assert bucket.calls["download"] == [LEGACY, SCOPED]

  @pytest.mark.asyncio
  async def test_reads_nothing_for_a_key_outside_the_company_and_answers_403(self, bucket: FakeBucket) -> None:
    result = await download_document_object(OTHER_COMPANY, COMPANY)
    assert (result.data, result.resolved_path) == (None, None)
    assert [e["status"] for e in result.errors] == [403]
    assert bucket.calls["download"] == []


class TestDownloadCompanyFolderObject:
  @pytest.mark.asyncio
  async def test_reads_a_key_in_the_company_folder_of_the_documents_bucket(self, bucket: FakeBucket) -> None:
    key = f"documents/{COMPANY}/reconciliation/manual_2350/2026-12-31/x.pdf"
    bucket.objects[key] = StoredBlob(b"%PDF")
    assert (await download_company_folder_object("documents", key, COMPANY)).data == b"%PDF"
    assert bucket.calls["download"] == [key]

  @pytest.mark.asyncio
  @pytest.mark.parametrize(("name", "key"), [("sie-files", SCOPED), ("documents", LEGACY), ("documents", OTHER_COMPANY)])
  async def test_reads_nothing_for_another_bucket_a_legacy_key_or_another_company_folder(self, bucket: FakeBucket, name: str, key: str) -> None:
    bucket.objects[key] = StoredBlob(b"%PDF")
    result = await download_company_folder_object(name, key, COMPANY)
    assert (result.data, [e["status"] for e in result.errors]) == (None, [403])
    assert bucket.calls["download"] == []


class TestSignDocumentObject:
  @pytest.mark.asyncio
  async def test_signs_a_key_inside_the_company(self, bucket: FakeBucket) -> None:
    bucket.objects[SCOPED] = StoredBlob(b"%PDF")
    url, error = await sign_document_object(SCOPED, COMPANY, 60)
    assert error is None
    assert url is not None and f"/sign/documents/{SCOPED}?token=" in url

  @pytest.mark.asyncio
  async def test_signs_nothing_for_a_key_outside_the_company(self, bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch) -> None:
    bucket.objects[OTHER_COMPANY] = StoredBlob(b"%PDF")
    signed: list[str] = []
    monkeypatch.setattr(bucket_module, "sign_object_token", lambda _op, path, _at: signed.append(path))
    assert await sign_document_object(OTHER_COMPANY, COMPANY, 60) == (None, "storage key is not inside the document company")
    assert signed == []
