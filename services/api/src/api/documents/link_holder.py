"""The verifikat a document is already attached to, and why that ends the question of moving it (port of
src/lib/documents/link-holder.ts).

enforce_document_journal_entry_immutability refuses ANY change of document_attachments.journal_entry_id once it is set,
whatever the status of the verifikat holding it: posted, reversed, draft. The only exemption is
relink_documents_to_correction, which correct_entry calls to carry the underlag from the corrected verifikat to its
correction. Every app-side guard must therefore refuse a move off ANY other holder; one that only refused a posted
holder let a document on a reversed verifikat through staging and into a raw trigger error at approval.
"""

from typing import TypedDict

from api.bookkeeping.voucher_series_resolver import format_voucher


class DocumentLinkHolder(TypedDict):
  journal_entry_id: str
  status: str | None
  voucher_series: str | None
  voucher_number: int | None


def _holder_label_sv(holder: DocumentLinkHolder | None) -> str:
  """ "verifikation A12", or the draft wording when the holder has no number yet."""
  if not holder:
    return "en annan verifikation"
  label = format_voucher(holder)
  return "ett verifikationsutkast" if label == "-" else f"verifikation {label}"


def _holder_label_en(holder: DocumentLinkHolder | None) -> str:
  if not holder:
    return "another verifikat"
  label = format_voucher(holder)
  if label == "-":
    return f"a draft verifikat (journal_entry_id {holder['journal_entry_id']})"
  status = holder.get("status")
  return f"verifikat {label} (journal_entry_id {holder['journal_entry_id']}, status {status if status is not None else 'unknown'})"


def document_held_elsewhere_reason_sv(holder: DocumentLinkHolder | None) -> str:
  """Swedish refusal for moving a document off the verifikat that holds it."""
  base = f"Bilagan är redan kopplad till {_holder_label_sv(holder)} och kan inte flyttas till en annan verifikation (BFL 5 kap 6 §)."
  status = holder.get("status") if holder else None
  if status == "reversed":
    return (
      f"{base} Verifikationen är makulerad och behåller sitt underlag. "
      + "Underlaget följer bara med till en rättelse som görs med Rätta (correct_entry) på den bokförda verifikationen."
    )
  if status == "posted":
    return f"{base} Är den verifikationen fel, rätta den (Rätta, correct_entry): då följer underlaget med till rättelsen."
  return base


def document_held_elsewhere_reason_en(holder: DocumentLinkHolder | None) -> str:
  """English counterpart for message_en, naming the holder by id so an agent can act on it."""
  base = (
    f"The document is already linked to {_holder_label_en(holder)} and cannot be moved to another verifikat: "
    + "a document link is permanent once set (BFL 5 kap 6 §)."
  )
  status = holder.get("status") if holder else None
  if status == "reversed":
    return (
      f"{base} A reversed verifikat keeps its underlag. Underlag travels to a correction only through "
      + "gnubok_correct_entry on the posted verifikat, which moves it to the correction automatically."
    )
  if status == "posted":
    return f"{base} If that verifikat is wrong, correct it with gnubok_correct_entry: the underlag moves to the correction."
  return base


def is_document_immutability_refusal(message: str | None) -> bool:
  """The immutability trigger's own refusal text."""
  return bool(message) and "BFL_DOCUMENT_IMMUTABILITY" in (message or "")


class DocumentAlreadyLinkedError(Exception):
  """Raised by link_to_journal_entry when the immutability trigger refuses the write. The message keeps the words
  "already linked" that the document link route maps to DOC_LINK_ALREADY_LINKED (409)."""

  code = "DOC_LINK_ALREADY_LINKED"

  def __init__(self, document_id: str) -> None:
    super().__init__(f"Failed to link document: document {document_id} is already linked to a journal entry and the link cannot change")
    self.name = "DocumentAlreadyLinkedError"
