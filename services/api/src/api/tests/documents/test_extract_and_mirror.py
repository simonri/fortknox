"""Port of src/lib/documents/inbox-extraction/__tests__/extract-and-mirror.test.ts (4 cases): the reader and the
document mirror are faked at their modules, as the TS mocked them."""

from typing import Any

import pytest
from api.documents.inbox_extraction import extract_and_mirror
from api.supplier_invoices import mirror_extraction
from api.supplier_invoices import service as purchasing
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INPUT = {"buffer": b"pdf", "mime_type": "application/pdf", "file_name": "f.pdf", "own_company": None}


class Fakes:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.answer: Any = None
    self.extract_calls: list[dict[str, Any]] = []
    self.mirror_calls: list[tuple[str, dict[str, Any]]] = []

    async def extract(**kwargs: Any) -> Any:
      self.extract_calls.append(kwargs)
      if isinstance(self.answer, Exception):
        raise self.answer
      return self.answer

    async def mirror(_session: AsyncSession, document_id: str, outcome: dict[str, Any]) -> None:
      self.mirror_calls.append((document_id, outcome))

    monkeypatch.setattr(purchasing, "extract_invoice_fields", extract)
    monkeypatch.setattr(mirror_extraction, "mirror_extraction_to_document", mirror)


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
  return Fakes(monkeypatch)


class TestExtractAndMirror:
  async def test_mirrors_exactly_what_the_extraction_answered_and_hands_it_back(self, session: AsyncSession, fakes: Fakes) -> None:
    fakes.answer = {"data": {"supplier": {"name": "x"}}, "rawText": "{}", "model": "m", "skipped": None}
    result = await extract_and_mirror(session, "doc-1", **INPUT)
    assert result is fakes.answer
    assert fakes.extract_calls == [{**INPUT, "email_context": None}]
    assert fakes.mirror_calls == [("doc-1", {"data": {"supplier": {"name": "x"}}, "rawText": "{}", "model": "m", "skipped": None, "failure": None})]

  async def test_passes_a_skip_reason_through_and_defaults_absent_fields_to_null(self, session: AsyncSession, fakes: Fakes) -> None:
    fakes.answer = {"data": {}, "rawText": None, "skipped": "unsupported_media"}
    await extract_and_mirror(session, "doc-1", **INPUT)
    assert fakes.mirror_calls == [("doc-1", {"data": {}, "rawText": None, "model": None, "skipped": "unsupported_media", "failure": None})]

  async def test_passes_a_provider_failure_through_so_the_stamp_can_say_the_provider_was_down(self, session: AsyncSession, fakes: Fakes) -> None:
    fakes.answer = {"data": {}, "rawText": None, "model": None, "failure": "provider_unavailable"}
    await extract_and_mirror(session, "doc-1", **INPUT)
    assert fakes.mirror_calls[0][1]["failure"] == "provider_unavailable"

  async def test_stamps_nothing_when_the_extraction_throws_so_the_row_keeps_its_reading(self, session: AsyncSession, fakes: Fakes) -> None:
    fakes.answer = RuntimeError("boom")
    with pytest.raises(RuntimeError, match="boom"):
      await extract_and_mirror(session, "doc-1", **INPUT)
    assert fakes.mirror_calls == []
