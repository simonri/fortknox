"""bookkeeping.api.12 against Accounted, recorded by docs/port/tools/parity/record_bookkeeping_api12.py through
bookkeeping_api12_oracle.ts: the document service's pure exports (magic bytes, stored mime type, the file check, the
storage key's filename sanitizing, the deterministic document id through isArchivedForOwnJournalEntry), the storage
proxy's URL helpers, packToLibraryRow over the whole catalogue, and the documents-owned values copied as stubs
(RULINGS 2026-11-15 ruling 1).

Bytes travel as arrays of numbers. The URL helpers read Accounted's NEXT_PUBLIC_SUPABASE_URL; the port reads
FORTKNOX_API_BASE_URL (RULINGS 7), set per case to the recorded storage origin.
"""

import dataclasses
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qsl

import pytest
from api.bookkeeping import packs, rules_model, storage_proxy
from api.bookkeeping.document_content import (
  build_document_storage_path,
  detect_file_magic,
  is_archived_for_own_journal_entry,
  resolve_stored_mime_type,
  validate_document_file,
  validate_document_magic_bytes,
)
from api.documents import service as documents
from api.settings import settings
from api.tests.parity.conftest import UNDEFINED


def _bytes(values: list[int]) -> bytes:
  return bytes(values)


def _declared(value: Any) -> Any:
  return None if value is UNDEFINED else value


def test_detect_file_magic(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(lambda b: detect_file_magic(_bytes(b)), parity_fixture("bookkeeping/api12_detect_file_magic.expected.json.gz"))


def test_validate_document_magic_bytes(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(
    lambda b, declared, allow: validate_document_magic_bytes(_bytes(b), declared, allow_image_type_mismatch=allow),
    parity_fixture("bookkeeping/api12_validate_magic_bytes.expected.json.gz"),
  )


def test_resolve_stored_mime_type(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(
    lambda b, declared: resolve_stored_mime_type(_bytes(b), _declared(declared)), parity_fixture("bookkeeping/api12_resolve_stored_mime_type.expected.json.gz")
  )


def test_validate_document_file(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(
    lambda size, declared: validate_document_file({"size": size, "type": _declared(declared)}),
    parity_fixture("bookkeeping/api12_validate_document_file.expected.json.gz"),
  )


def test_document_storage_path(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(build_document_storage_path, parity_fixture("bookkeeping/api12_document_storage_path.expected.json.gz"))


def test_is_archived_for_own_journal_entry_pins_the_deterministic_document_id(parity_fixture: Any, assert_parity: Any) -> None:
  fixture = parity_fixture("bookkeeping/api12_is_archived_for_own_journal_entry.expected.json.gz")
  assert any(case.result is True for case in fixture.cases)
  assert_parity(is_archived_for_own_journal_entry, fixture)


def _resolution(result: storage_proxy.StorageProxyResolution) -> dict[str, Any]:
  return {"ok": True, "url": result.url} if result.ok else {"ok": False, "reason": result.reason}


def test_resolve_upstream_storage_url(parity_fixture: Any, assert_parity: Any, monkeypatch: pytest.MonkeyPatch) -> None:
  def resolve(storage: str, path: str, query: str, token: str | None) -> dict[str, Any]:
    monkeypatch.setattr(settings, "API_BASE_URL", storage)
    return _resolution(storage_proxy.resolve_upstream_storage_url(path, parse_qsl(query, keep_blank_values=True), token))

  assert_parity(resolve, parity_fixture("bookkeeping/api12_resolve_upstream_storage_url.expected.json.gz"))


def test_to_same_origin_storage_request(parity_fixture: Any, assert_parity: Any, monkeypatch: pytest.MonkeyPatch) -> None:
  fixture = parity_fixture("bookkeeping/api12_to_same_origin_storage_request.expected.json.gz")
  # The proxy route is Accounted's /api/storage minus /api (PLAN 1 decision 4): the one recorded difference.
  fixture.cases[:] = [
    dataclasses.replace(case, result={**case.result, "url": case.result["url"].replace("/api/storage/", f"{storage_proxy.STORAGE_PROXY_ROUTE}/", 1)})
    for case in fixture.cases
  ]
  assert any(case.result["headers"] for case in fixture.cases)

  def same_origin(storage: str, app: str, url: str) -> dict[str, Any]:
    monkeypatch.setattr(settings, "API_BASE_URL", storage)
    return storage_proxy.to_same_origin_storage_request(url, app)

  assert_parity(same_origin, fixture)


def test_storage_token_from_authorization(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(storage_proxy.storage_token_from_authorization, parity_fixture("bookkeeping/api12_storage_token_from_authorization.expected.json.gz"))


def test_inline_safe_mime_type(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(storage_proxy.inline_safe_mime_type, parity_fixture("bookkeeping/api12_inline_safe_mime_type.expected.json.gz"))


def test_document_key_from_proxy_path(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(storage_proxy.document_key_from_proxy_path, parity_fixture("bookkeeping/api12_document_key_from_proxy_path.expected.json.gz"))


def _js_numbers(value: Any) -> Any:
  """The port's floats as the shortest round-trip digits JS wrote them in."""
  if isinstance(value, float):
    return Decimal(repr(value))
  if isinstance(value, dict):
    return {k: _js_numbers(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_js_numbers(v) for v in value]
  return value


def test_pack_to_library_row_over_the_catalogue(parity_fixture: Any, assert_parity: Any) -> None:
  def rows() -> dict[str, Any]:
    loaded = packs.load_packs()
    return {"errors": [], "rows": [[p.pack.meta.slug, _js_numbers(packs.pack_to_library_row(p.pack))] for p in packs.sort_packs(loaded.packs)]}

  assert_parity(rows, parity_fixture("bookkeeping/api12_pack_rows.expected.json.gz"))


def test_rule_direction(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(rules_model.rule_direction, parity_fixture("bookkeeping/api12_rule_direction.expected.json.gz"))


def test_rule_then(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(lambda row: [dataclasses.asdict(t) for t in rules_model.rule_then(row)], parity_fixture("bookkeeping/api12_rule_then.expected.json.gz"))


def test_rule_origin(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(rules_model.rule_origin, parity_fixture("bookkeeping/api12_rule_origin.expected.json.gz"))


def test_rule_step(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(rules_model.rule_step, parity_fixture("bookkeeping/api12_rule_step.expected.json.gz"))


def test_hits_until_auto(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(rules_model.hits_until_auto, parity_fixture("bookkeeping/api12_hits_until_auto.expected.json.gz"))


def test_documents_owner_value_stubs(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(
    lambda: {
      "ALLOWED_DOCUMENT_TYPES": list(documents.ALLOWED_DOCUMENT_TYPES),
      "OFFICE_DOCUMENT_TYPES": list(documents.OFFICE_DOCUMENT_TYPES),
      "DOC_DELETE_LINKED_CODE": documents.DOC_DELETE_LINKED_CODE,
    },
    parity_fixture("bookkeeping/api12_owner_values.expected.json.gz"),
  )
