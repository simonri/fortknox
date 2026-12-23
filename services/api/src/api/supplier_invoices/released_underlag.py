"""The underlag of a supplier invoice that no longer books its purchase, released for a new registration: port of
releasesItsUnderlag and releasesItsUnderlagNow of src/lib/supplier-invoices/released-underlag.ts (ported early by
purchasing.delta.02 for GET /supplier-invoices/{id}; the registration doors' half is purchasing.api.10's).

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
