"""src/lib/documents/link-holder.ts against the TS (recorded with docs/port/tools/parity/record_documents_api05.py at the
pin): the Swedish and English refusals for moving a document off the verifikat that holds it, byte for byte."""

from typing import Any

from api.documents.link_holder import document_held_elsewhere_reason_en, document_held_elsewhere_reason_sv


def test_the_swedish_refusal_is_the_ts_text(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(document_held_elsewhere_reason_sv, parity_fixture("documents/link_holder_reason_sv.expected.json.gz"))


def test_the_english_refusal_is_the_ts_text(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(document_held_elsewhere_reason_en, parity_fixture("documents/link_holder_reason_en.expected.json.gz"))
