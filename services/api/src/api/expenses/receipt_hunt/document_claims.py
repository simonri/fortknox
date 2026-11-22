"""Who already holds a document: port of src/lib/receipt-hunt/document-claims.ts (purchasing.api.04).

A claim is a link waiting for approval, or a bank transaction the document is attached to. One document normally
backs one purchase, but an invoice paid in two instalments legitimately backs two bank rows, so a claim is something
to show, not something to refuse.
"""

from collections.abc import Iterable, Mapping
from typing import Any, TypedDict

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message, pg_row


class DocumentClaim(TypedDict):
  document_id: str
  operation_id: str | None  # the waiting link proposal, when the claim is a pending one
  transaction_id: str | None
  journal_entry_id: str | None


LINK_OPERATION_TYPES = ("attach_document_to_transaction", "link_document_to_voucher", "link_documents_to_vouchers")
WAITING_STATUSES = ("pending", "committing")


async def load_document_claims(session: AsyncSession, company_id: Any, document_ids: Iterable[str]) -> dict[str, list[DocumentClaim]]:
  """Every claim on the given documents, keyed by document id: waiting links first (in operation id order), then the
  transactions each document is attached to."""
  wanted = dict.fromkeys(document_ids)
  claims: dict[str, list[DocumentClaim]] = {}
  if not wanted:
    return claims

  def add(claim: DocumentClaim) -> None:
    claims.setdefault(claim["document_id"], []).append(claim)

  pending = (
    await session.execute(
      text("""
        SELECT id::text AS id, params FROM pending_operations
         WHERE company_id = CAST(:c AS uuid) AND operation_type = ANY(:types) AND status = ANY(:statuses)
         ORDER BY id ASC
      """),
      {"c": str(company_id), "types": list(LINK_OPERATION_TYPES), "statuses": list(WAITING_STATUSES)},
    )
  ).mappings()
  pending_rows = [dict(r) for r in pending]
  try:
    async with session.begin_nested():
      attached = [
        pg_row(r)
        for r in (
          await session.execute(
            text("SELECT id, document_id FROM transactions WHERE company_id = CAST(:c AS uuid) AND document_id = ANY(CAST(:ids AS uuid[]))"),
            {"c": str(company_id), "ids": list(wanted)},
          )
        ).mappings()
      ]
  except DBAPIError as error:
    raise RuntimeError(f"Failed to read attached documents: {pg_error_message(error)}") from error

  for op in pending_rows:
    p: Mapping[str, Any] = op["params"] or {}
    document_id = p.get("document_id")
    if isinstance(document_id, str) and document_id and document_id in wanted:
      add({"document_id": document_id, "operation_id": op["id"], "transaction_id": p.get("transaction_id"), "journal_entry_id": p.get("journal_entry_id")})
    for link in p.get("links") or []:
      link_document = link.get("document_id")
      if isinstance(link_document, str) and link_document and link_document in wanted:
        add({"document_id": link_document, "operation_id": op["id"], "transaction_id": None, "journal_entry_id": link.get("journal_entry_id")})
  for row in attached:
    add({"document_id": row["document_id"], "operation_id": None, "transaction_id": row["id"], "journal_entry_id": None})
  return claims


def shared_document_warning(claims: Iterable[Mapping[str, Any]], target: Mapping[str, Any]) -> str | None:
  """The warning for staging a link with a document something else already holds, or None. `target` is the link
  being staged, so it never warns about itself (a retry of the same link is the idempotency path's job)."""
  target_tx = target.get("transaction_id")
  target_je = target.get("journal_entry_id")
  others = [c for c in claims if not (target_tx and c.get("transaction_id") == target_tx) and not (target_je and c.get("journal_entry_id") == target_je)]
  if not others:
    return None

  def where(c: Mapping[str, Any]) -> str:
    if c.get("operation_id"):
      suffix = ""
      if c.get("transaction_id"):
        suffix = f" (banktransaktion {c['transaction_id'][:8]})"
      elif c.get("journal_entry_id"):
        suffix = f" (verifikat {c['journal_entry_id'][:8]})"
      return f"förslag {c['operation_id'][:8]}{suffix}"
    return f"banktransaktion {c['transaction_id'][:8]}"

  places = "; ".join(where(c) for c in others)
  return (
    f"Samma underlag är redan kopplat eller föreslaget: {places}. Ett underlag hör normalt till ett köp. Godkänn båda bara om det är en faktura som"
    + " betalats i flera delar, annars avvisa det som är fel."
  )
