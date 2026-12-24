"""The Underskrifter page body, shared by the K2 and K3 documents (src/lib/bokslut/arsredovisning/signatures-pdf.tsx): the
board's signatures (ÅRL 2 kap. 7 §) in the three renders of signature_pages.py, then the revisorspåteckning: the revisor's
hänvisning to the revisionsberättelse on the årsredovisning (aktiebolag: ABL 9 kap. 28 § andra stycket, every revisor when
there are several, 28 a §; ekonomisk förening: 8 kap. 32 § lagen (2018:672) om ekonomiska föreningar). The provision cited
comes from the form's profile (revisorspateckning_lagrum). The same sentence the iXBRL tags (ixbrl/revisorspateckning.py).

- 'draft': who is registered as revisor and a note on when the påteckning is made.
- 'signing': the paper copy, with a line per revisor and the date or a blank to fill in.
- 'e_signing': the copy the board signs with BankID. The revisor is not in that request and the revisionsberättelse is not
  given yet, so the copy names the revisor and leaves the påteckning to the revisor's own signature, without a date or an
  opinion sentence.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from api.annual_report.datering import arsredovisning_datering
from api.annual_report.ixbrl.revisorspateckning import pateckning_datum, pateckning_lead, pateckning_mening
from api.annual_report.pdf_document import BLANK_DATE, Block, Cell, Group, Row, Text, heading, place_prefix
from api.annual_report.signature_pages import (
  DRAFT_NO_SIGNERS,
  DRAFT_SIGNATURES_NOTE,
  E_SIGNING_SIGNATURES_NOTE,
  ArsredovisningPdfMode,
  signature_date,
)
from api.annual_report.workflow_schemas import is_auditor_role
from api.companies.entity_type import is_entity_type, revisorspateckning_lagrum

type _Signature = Mapping[str, Any]

_BLANK_BOARD_SIGNATURE: _Signature = {"role": "Styrelseledamot", "name": "", "signed_at": None}
_BLANK_REVISOR_SIGNATURE: _Signature = {"role": "Revisor", "name": "", "signed_at": None}


def _pateckning_lagrum(entity_type: str | None) -> str | None:
  """The provision the form's law has for the påteckning, or None (an unknown form, or no statute)."""
  return revisorspateckning_lagrum(entity_type) if is_entity_type(entity_type) else None


def _cite(lagrum: str | None) -> str:
  return f" ({lagrum})" if lagrum else ""


def draft_pateckning_note(lagrum: str | None) -> str:
  """The draft's note on the påteckning, citing the form's own provision, none when it has none."""
  return (
    f"Utkast. Revisorn gör en hänvisning till revisionsberättelsen på årsredovisningen när revisionsberättelsen har lämnats{_cite(lagrum)}. "
    "Påteckningen med datum kommer med i den version som låses för underskrift."
  )


def e_signing_pateckning_note(lagrum: str | None) -> str:
  """The e-signing copy's note on the påteckning, citing the form's own provision, none when it has none."""
  return (
    f"Revisorn gör sin hänvisning till revisionsberättelsen{_cite(lagrum)} när revisionsberättelsen har lämnats. "
    "Datum för påteckningen framgår av revisorns underskrift."
  )


def board_signatures(data: Mapping[str, Any]) -> list[_Signature]:
  """The board's signatures: every renderer of the Underskrifter page lists these."""
  return [signature for signature in data["signatures"] if not is_auditor_role(signature["role"])]


def _signer_row(signature: _Signature, date_text: str | None = None) -> Row:
  """A registered signer, on a copy that is not signed by hand."""
  cells = [Cell(signature["name"]), Cell(signature["role"], "signer-role")]
  if date_text is not None:
    cells.append(Cell(date_text, "signer-date"))
  return Row(cells, "signer")


def _signature_line(signature: _Signature, date_text: str) -> Row:
  """A line to sign by hand, the signer's name on it."""
  return Row([Cell(signature["name"] or " ", "slot"), Cell(signature["role"], "signer-role"), Cell(date_text, "signer-date")], "signature-line")


def signatures_blocks(data: Mapping[str, Any], mode: ArsredovisningPdfMode) -> list[Block]:
  """The board's signatures. A version locked for signature keeps the blank lines the board fills in by hand; a draft
  prints who is registered and a note instead; the e-signing copy carries no date and no line. The revisor's slots follow
  as the påteckning."""
  signers = board_signatures(data)
  office = data["company"]["registered_office"]
  datering = arsredovisning_datering(signature["signed_at"] for signature in signers)
  blocks: list[Block]
  if mode == "draft":
    blocks = [Text(DRAFT_SIGNATURES_NOTE, "draft-note")]
    if datering:
      blocks.append(Text(f"{place_prefix(office)}{datering}"))
    if not signers:
      blocks.append(Text(DRAFT_NO_SIGNERS))
    blocks += [_signer_row(signature, _dated("Undertecknad", signature)) for signature in signers]
  elif mode == "e_signing":
    blocks = [Text(E_SIGNING_SIGNATURES_NOTE)]
    if office:
      blocks.append(Text(office))
    blocks += [_signer_row(signature) for signature in signers]
  else:
    blocks = [Text(f"{place_prefix(office)}{datering or BLANK_DATE}")]
    # Each signer states the date of their signature (ÅRL 2 kap. 7 §).
    blocks += [
      _signature_line(signature, f"Datum: {signature_date(signature['signed_at']) or '____________'}") for signature in signers or [_BLANK_BOARD_SIGNATURE] * 2
    ]
  return [*blocks, *_revisorspateckning(data, mode)]


def _dated(verb: str, signature: _Signature) -> str:
  day = signature_date(signature["signed_at"])
  return f"{verb} {day}" if day else ""


def _revisorspateckning(data: Mapping[str, Any], mode: ArsredovisningPdfMode) -> Sequence[Block]:
  revisorer = [signature for signature in data["signatures"] if is_auditor_role(signature["role"])]
  facts = data.get("auditor_pateckning") or {}
  if not revisorer and not facts.get("required"):
    return []
  firm = facts.get("firm_name")
  lagrum = _pateckning_lagrum(data["company"]["entity_type"])
  firm_line: list[Block] = [Text(firm)] if firm else []

  blocks: list[Block]
  if mode == "draft":
    blocks = [Text(draft_pateckning_note(lagrum), "draft-note"), *firm_line]
    if not revisorer:
      blocks.append(Text("Ingen revisor är registrerad bland undertecknarna ännu."))
    blocks += [_signer_row(revisor, _dated("Påtecknad", revisor)) for revisor in revisorer]
  elif mode == "e_signing":
    blocks = [Text(e_signing_pateckning_note(lagrum)), *firm_line, *(_signer_row(revisor) for revisor in revisorer)]
  else:
    datum = pateckning_datum([signature_date(revisor["signed_at"]) for revisor in revisorer])
    mening = pateckning_mening(facts.get("opinion"), len(revisorer), bool(firm))
    blocks = [Text(f"{pateckning_lead(max(len(revisorer), 1), bool(firm))} {datum or BLANK_DATE}.")]
    if mening:
      blocks.append(Text(mening))
    blocks += [*firm_line, *(_signature_line(revisor, " ") for revisor in revisorer or [_BLANK_REVISOR_SIGNATURE])]
  return [Group([heading("Revisorspåteckning"), *blocks])]
