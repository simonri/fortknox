"""The underlag of a supplier invoice that no longer books its purchase, released for a new registration: port of
src/lib/supplier-invoices/released-underlag.ts.

A credit takes the purchase out of the books, and a registration taken back out with a storno rests at 'reversed'.
The document stays on the invoice and its verifikat for good (BFL 7 kap), but nothing books the purchase any more, so
the same document may back a new registration: an invoice registered on the wrong supplier is credited and registered
again on the right one (BFL 5 kap 5 §). The new registration gets a row of its own, a byte-identical copy, never the
original moved. Registered again, the underlag is held again, so one credit releases it into one live invoice. A credit
note never releases its document.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.service import link_basis_columns
from api.documents import link_document
from api.documents.inbox_item_state import document_hold_of, with_document_hold

# The registration stood but its copy of the released underlag could not be made: the invoice keeps the original, and its
# verifikat waits for its underlag.
RELEASED_UNDERLAG_COPY_FAILED_WARNING = {
  "code": "DOCUMENT_LINK_FAILED",
  "message_sv": "Fakturan registrerades, men underlaget kunde inte kopplas till verifikationen.",
  "message_en": "The invoice was registered, but the document could not be linked to the voucher.",
}

# The statuses of an original invoice that may no longer book its purchase.
UNDERLAG_RELEASING_STATUSES = ("credited", "reversed")


def releases_its_underlag(invoice: Mapping[str, Any]) -> bool:
  """The status reading alone, for a first filter; what decides is releases_its_underlag_now, which also asks whether a
  credit still stands."""
  return invoice.get("is_credit_note") is not True and invoice.get("status") in UNDERLAG_RELEASING_STATUSES


async def _released_among(session: AsyncSession, company_id: UUID | str, invoices: Sequence[Mapping[str, Any]]) -> set[str]:
  """Which of `invoices` no longer book their purchase, read now: a reversed original, and a credited one whose credit
  still stands, that is a live credit note whose verifikat is posted, or that needed none because the original never
  reached the books. A kreditfaktura's verifikat reversed by hand leaves both rows at 'credited' while the registration
  books the purchase again: that original holds its underlag."""
  candidates = [invoice for invoice in invoices if releases_its_underlag(invoice)]
  released = {str(invoice["id"]) for invoice in candidates if invoice["status"] == "reversed"}
  credited = {str(invoice["id"]): invoice for invoice in candidates if invoice["status"] == "credited"}
  if not credited:
    return released
  notes = (
    await session.execute(
      text("""
        SELECT n.credited_invoice_id, n.registration_journal_entry_id IS NOT NULL AS has_entry,
               EXISTS (SELECT 1 FROM journal_entries je
                        WHERE je.id = n.registration_journal_entry_id AND je.company_id = n.company_id AND je.status = 'posted') AS entry_posted
          FROM supplier_invoices n
         WHERE n.company_id = CAST(:c AS uuid) AND n.is_credit_note AND n.status <> 'reversed' AND n.credited_invoice_id = ANY(CAST(:ids AS uuid[]))
      """),
      {"c": str(company_id), "ids": list(credited)},
    )
  ).all()
  for original_id, has_entry, entry_posted in notes:
    original = credited[str(original_id)]
    if entry_posted if has_entry else not original.get("registration_journal_entry_id"):
      released.add(str(original_id))
  return released


async def releases_its_underlag_now(session: AsyncSession, company_id: UUID | str, invoice: Mapping[str, Any]) -> bool:
  """Whether the invoice's underlag can be registered again now. The detail page's hint; the doors ask for themselves."""
  return str(invoice["id"]) in await _released_among(session, company_id, [invoice])


async def _released_entries(session: AsyncSession, company_id: UUID | str, entry_ids: Sequence[str], except_id: str | None = None) -> set[str]:
  """The verifikat among `entry_ids` that no longer book the purchase of the underlag they hold: the registration or
  payment verifikat of an invoice that released it, or the kreditfaktura's verifikat of one. Every other verifikat, spent
  or live, keeps holding its document. The own verifikat of `except_id`, the invoice asking, never count as holding."""
  if not entry_ids:
    return set()
  owners = (
    (
      await session.execute(
        text("""
          SELECT id, status, is_credit_note, registration_journal_entry_id, credited_invoice_id, payment_journal_entry_id
            FROM supplier_invoices
           WHERE company_id = CAST(:c AS uuid)
             AND (registration_journal_entry_id = ANY(CAST(:ids AS uuid[])) OR payment_journal_entry_id = ANY(CAST(:ids AS uuid[])))
        """),
        {"c": str(company_id), "ids": list(entry_ids)},
      )
    )
    .mappings()
    .all()
  )
  # The originals to judge: the owners themselves, and the originals of the credit notes among them.
  originals: dict[str, Mapping[str, Any]] = {str(o["id"]): o for o in owners if not o["is_credit_note"]}
  missing = {str(o["credited_invoice_id"]) for o in owners if o["is_credit_note"] and o["credited_invoice_id"]} - originals.keys()
  if missing:
    found = await session.execute(
      text("""
        SELECT id, status, is_credit_note, registration_journal_entry_id
          FROM supplier_invoices WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))
      """),
      {"c": str(company_id), "ids": sorted(missing)},
    )
    originals.update({str(row["id"]): row for row in found.mappings()})
  released = await _released_among(session, company_id, list(originals.values()))

  def owner_is_released(owner: Mapping[str, Any]) -> bool:
    original = owner["credited_invoice_id"] if owner["is_credit_note"] else owner["id"]
    return original is not None and (str(original) == except_id or str(original) in released)

  dead: set[str] = set()
  for entry_id in entry_ids:
    own = [o for o in owners if entry_id in (str(o["registration_journal_entry_id"]), str(o["payment_journal_entry_id"]))]
    if own and all(owner_is_released(o) for o in own):
      dead.add(entry_id)
  return dead


async def _live_holder_of(session: AsyncSession, company_id: UUID | str, document_id: str, except_id: str | None) -> dict[str, str] | None:
  """What books the underlag now, the invoice `except_id` left out: an original invoice that has not released it, naming
  the document or a byte-identical copy (the same hash), or a posted verifikat holding either that is not the own
  verifikat of an invoice that released it. {"supplier_invoice_id"} or {"journal_entry_id"}, None when nothing does."""
  company = str(company_id)
  sha256_hash = (
    await session.execute(
      text("SELECT sha256_hash FROM document_attachments WHERE id = CAST(:d AS uuid) AND company_id = CAST(:c AS uuid)"), {"c": company, "d": document_id}
    )
  ).scalar_one_or_none()
  same_bytes = "d.sha256_hash = :h" if sha256_hash else "d.id = CAST(:d AS uuid)"
  key = {"c": company, **({"h": sha256_hash} if sha256_hash else {"d": document_id})}

  users = (
    (
      await session.execute(
        text(f"""
          SELECT si.id, si.status, si.is_credit_note, si.registration_journal_entry_id
            FROM supplier_invoices si JOIN document_attachments d ON d.id = si.document_id
           WHERE si.company_id = CAST(:c AS uuid) AND si.is_credit_note = false AND {same_bytes}
             AND (CAST(:e AS uuid) IS NULL OR si.id <> CAST(:e AS uuid))
        """),
        {**key, "e": except_id},
      )
    )
    .mappings()
    .all()
  )
  released = await _released_among(session, company_id, users)
  for invoice in users:
    if str(invoice["id"]) not in released:
      return {"supplier_invoice_id": str(invoice["id"])}

  held = await session.execute(
    text(f"""
      SELECT DISTINCT d.journal_entry_id
        FROM document_attachments d JOIN journal_entries je ON je.id = d.journal_entry_id
       WHERE d.company_id = CAST(:c AS uuid) AND je.status = 'posted' AND {same_bytes}
    """),
    key,
  )
  entry_ids = [str(entry_id) for entry_id in held.scalars()]
  dead = await _released_entries(session, company_id, entry_ids, except_id)
  live = next((entry_id for entry_id in entry_ids if entry_id not in dead), None)
  return {"journal_entry_id": live} if live else None


async def registered_again_as(session: AsyncSession, company_id: UUID | str, invoice: Mapping[str, Any]) -> dict[str, str] | None:
  """What books a credited invoice's underlag again: a live invoice registered from the document or a byte-identical
  copy, or a posted verifikat holding either; None when nothing does. Undoing the credit would bring the invoice back
  beside it: the purchase booked twice."""
  if not invoice.get("document_id"):
    return None
  return await _live_holder_of(session, company_id, str(invoice["document_id"]), str(invoice["id"]))


async def released_for_registration(session: AsyncSession, company_id: UUID | str, row: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str | None]]:
  """An inbox item as the doors that register it read it, `row` read with INBOX_ITEM_DOCUMENT_HOLD: with_document_hold's
  reading, with a pointer at an invoice that released its underlag, and a document on that invoice's own verifikat,
  holding nothing. Only while nothing else books the underlag: registered or booked again already, the item answers as
  converted to that invoice, or as booked on that verifikat. Every list and count keeps the plain reading. A failed read
  raises, so a door fails closed.

  The second value is the release: `supplier_invoice_id`, the invoice whose pointer the new registration takes over, and
  `copy_from_document_id`, the item's document when the new registration gets a copy of it."""
  nothing: dict[str, str | None] = {"supplier_invoice_id": None, "copy_from_document_id": None}
  release = dict(nothing)

  pointer = row.get("created_supplier_invoice_id")
  if pointer:
    invoice = (
      (
        await session.execute(
          text("""
            SELECT id, status, is_credit_note, registration_journal_entry_id
              FROM supplier_invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
          """),
          {"id": str(pointer), "c": str(company_id)},
        )
      )
      .mappings()
      .first()
    )
    if invoice is not None and await releases_its_underlag_now(session, company_id, invoice):
      release["supplier_invoice_id"] = str(pointer)

  document_id = row.get("document_id")
  held_by = document_hold_of(row)["journal_entry_id"]
  if document_id and held_by and await _released_entries(session, company_id, [str(held_by)]):
    release["copy_from_document_id"] = str(document_id)

  held = with_document_hold(row)
  if release == nothing:
    return held, release

  holder = await _live_holder_of(session, company_id, str(document_id), None) if document_id else None
  if holder is not None:
    if "supplier_invoice_id" in holder:
      return {**held, "created_supplier_invoice_id": holder["supplier_invoice_id"]}, nothing
    return {**held, "document_journal_entry_id": holder["journal_entry_id"]}, nothing
  item = {**held, "document_journal_entry_id": None if release["copy_from_document_id"] else held["document_journal_entry_id"]}
  if release["supplier_invoice_id"]:
    item["created_supplier_invoice_id"] = None
  return item, release


@dataclass(frozen=True, slots=True)
class DocumentForRegistration:
  """Whether a document can be the underlag of a new registration, and how. `copy`: it sits on the own verifikat of an
  invoice that released it, so the registration gets a copy. Refused, `reason` says why, and `supplier_invoice_id` names
  the invoice that still uses it."""

  ok: bool
  copy: bool = False
  reason: Literal["document_unavailable", "document_already_used"] | None = None
  supplier_invoice_id: str | None = None


_UNAVAILABLE = DocumentForRegistration(ok=False, reason="document_unavailable")


async def document_for_registration(session: AsyncSession, company_id: UUID | str, document_id: str) -> DocumentForRegistration:
  """The checks a registration from a named document runs (POST /supplier-invoices with document_id). A document on any
  verifikat is refused, unless that verifikat is the own verifikat of an invoice that released it. A failed read raises."""
  try:
    key = {"d": str(UUID(document_id)), "c": str(company_id)}
  except ValueError:
    return _UNAVAILABLE  # a malformed id finds nothing
  document = (
    await session.execute(text("SELECT journal_entry_id FROM document_attachments WHERE id = CAST(:d AS uuid) AND company_id = CAST(:c AS uuid)"), key)
  ).first()
  if document is None:
    return _UNAVAILABLE
  copy = document.journal_entry_id is not None
  if copy and not await _released_entries(session, company_id, [str(document.journal_entry_id)]):
    return _UNAVAILABLE

  users = (
    (
      await session.execute(
        text("""
          SELECT id, status, is_credit_note, registration_journal_entry_id
            FROM supplier_invoices WHERE company_id = CAST(:c AS uuid) AND document_id = CAST(:d AS uuid)
        """),
        key,
      )
    )
    .mappings()
    .all()
  )
  released = await _released_among(session, company_id, users)
  live = next((str(invoice["id"]) for invoice in users if str(invoice["id"]) not in released), None)
  if live is not None:
    return DocumentForRegistration(ok=False, reason="document_already_used", supplier_invoice_id=live)
  # Released: unless something books it again already, on a copy of it.
  if copy or users:
    holder = await _live_holder_of(session, company_id, document_id, None)
    if holder is not None and "supplier_invoice_id" in holder:
      return DocumentForRegistration(ok=False, reason="document_already_used", supplier_invoice_id=holder["supplier_invoice_id"])
    if holder is not None:
      return _UNAVAILABLE
  return DocumentForRegistration(ok=True, copy=copy)


async def copy_released_underlag(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, *, source_document_id: str, supplier_invoice_id: str, journal_entry_id: str | None
) -> str:
  """Give a new registration its copy of a released underlag: on its registration verifikat when it posted one now, else
  on no verifikat yet, for the invoice's booking to anchor (a deferring company, kontantmetoden). The invoice then names
  the copy. Returns the copy's id; raises when no copy could be made, and the caller warns, since the registration
  stands."""
  if journal_entry_id is not None:
    copied = await link_document.link_document_copy_to_voucher(
      session,
      company_id,
      user_id,
      link_document.LinkDocumentInput(document_id=source_document_id, journal_entry_id=journal_entry_id),
      # The verifikat was booked from this document.
      link_basis=link_basis_columns("user_created"),
    )
    if isinstance(copied, link_document.LinkDocumentRefusal):
      raise RuntimeError(f"released underlag: the copy was refused ({copied.code})")
    copy_id = str(copied.document["id"])
  else:
    copy = await link_document.archive_document_copy(session, company_id, user_id, source_document_id, f"supplier-invoice:{supplier_invoice_id}")
    if copy is None:
      raise RuntimeError("released underlag: the source document is gone")
    copy_id = str(copy["id"])

  # Only while the invoice still names the original.
  await session.execute(
    text("""
      UPDATE supplier_invoices SET document_id = CAST(:copy AS uuid)
       WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND document_id = CAST(:source AS uuid)
    """),
    {"copy": copy_id, "id": supplier_invoice_id, "c": str(company_id), "source": source_document_id},
  )
  return copy_id
