"""The underlag of a supplier invoice that no longer books its purchase, released for a new registration: port of
releasesItsUnderlag, releasesItsUnderlagNow and registeredAgainAs of src/lib/supplier-invoices/released-underlag.ts
(ported early by purchasing.delta.02 for GET /supplier-invoices/{id} and purchasing.delta.10 for "Ångra kreditering";
the registration doors' half is purchasing.api.10's).

A credit takes the purchase out of the books, and a registration taken back out with a storno rests at 'reversed'.
The document stays on the invoice and its verifikat for good (BFL 7 kap), but nothing books the purchase any more, so
the same document may back a new registration. A credit note never releases its document.
"""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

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
