"""api.documents.link_holder (src/lib/documents/link-holder.ts, which has no TS test of its own; the refusal texts are
pinned by tests/parity/documents/test_parity_link_holder.py)."""

from api.documents.link_holder import DocumentAlreadyLinkedError, is_document_immutability_refusal


class TestImmutabilityRefusal:
  def test_reads_the_trigger_text_only(self) -> None:
    assert is_document_immutability_refusal("BFL_DOCUMENT_IMMUTABILITY: cannot clear or change journal_entry_id on document x once set")
    assert not is_document_immutability_refusal("Cannot attach documents to entries in a locked/closed fiscal period")
    assert not is_document_immutability_refusal("")
    assert not is_document_immutability_refusal(None)


class TestDocumentAlreadyLinkedError:
  def test_keeps_the_words_the_link_route_maps_to_409(self) -> None:
    err = DocumentAlreadyLinkedError("doc-1")
    assert err.code == "DOC_LINK_ALREADY_LINKED"
    assert err.name == "DocumentAlreadyLinkedError"
    assert str(err) == "Failed to link document: document doc-1 is already linked to a journal entry and the link cannot change"
