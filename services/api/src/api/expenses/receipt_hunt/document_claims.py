"""Who already holds a document: port of src/lib/receipt-hunt/document-claims.ts (purchasing.api.04).

A claim is a link waiting for approval, or a bank transaction the document is attached to. One document backs one purchase
and sits on one bank row at a time: attaching it to another unbooked row moves it there (crm#1950), so a claim on a bank
transaction is something to show, not something to refuse. An invoice paid in two instalments gets a copy on the second
verifikat. A waiting link to another verifikat is different: see conflicting_voucher_claims.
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
  return (await load_document_claims_and_waiting_links(session, company_id, document_ids))[0]


async def load_document_claims_and_waiting_links(
  session: AsyncSession, company_id: Any, document_ids: Iterable[str]
) -> tuple[dict[str, list[DocumentClaim]], int]:
  """load_document_claims, plus how many single link_document_to_voucher proposals the company already has waiting, read
  from the same rows: an agent staging the third one in a row is told about the bulk tool (crm#1207)."""
  wanted = dict.fromkeys(document_ids)
  claims: dict[str, list[DocumentClaim]] = {}
  if not wanted:
    return claims, 0

  def add(claim: DocumentClaim) -> None:
    claims.setdefault(claim["document_id"], []).append(claim)

  pending = (
    await session.execute(
      text("""
        SELECT id::text AS id, operation_type, params FROM pending_operations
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
    if isinstance(document_id, str) and document_id and document_id in wanted and p.get("copy") is not True:
      add({"document_id": document_id, "operation_id": op["id"], "transaction_id": p.get("transaction_id"), "journal_entry_id": p.get("journal_entry_id")})
    for link in p.get("links") or []:
      # A copy row leaves the document itself free: approving it archives a new row for its verifikat, so it claims
      # nothing another link could collide with.
      if link.get("copy") is True:
        continue
      link_document = link.get("document_id")
      if isinstance(link_document, str) and link_document and link_document in wanted:
        add({"document_id": link_document, "operation_id": op["id"], "transaction_id": None, "journal_entry_id": link.get("journal_entry_id")})
  for row in attached:
    add({"document_id": row["document_id"], "operation_id": None, "transaction_id": row["id"], "journal_entry_id": None})
  return claims, sum(1 for op in pending_rows if op["operation_type"] == "link_document_to_voucher")


def conflicting_voucher_claims(claims: Iterable[DocumentClaim], journal_entry_id: str) -> list[DocumentClaim]:
  """The waiting proposals that link the document straight to a verifikat other than `journal_entry_id`. At most one of
  them and the link being staged can commit: document_attachments.journal_entry_id holds one verifikat, and
  enforce_document_journal_entry_immutability refuses every later change of it (crm#1158), so a voucher link refuses at
  staging when this is non-empty."""
  return [c for c in claims if c["operation_id"] is not None and c["journal_entry_id"] is not None and c["journal_entry_id"] != journal_entry_id]


def shared_document_warning(claims: Iterable[Mapping[str, Any]], target: Mapping[str, Any]) -> str | None:
  """The warning for staging a link with a document something else already holds, or None. `target` is the link
  being staged, so it never warns about itself (a retry of the same link is the idempotency path's job).

  Between bank transactions the document moves: the attach approved last holds it and the other row is left without, so
  the warning says so and never invites approving both. Once a verifikat is on either side, only one verifikat can ever
  hold the document."""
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
  if "journal_entry_id" in target or any(c.get("journal_entry_id") is not None for c in others):
    return (
      f"Samma underlag är redan kopplat eller föreslaget: {places}. Ett underlag kan bara kopplas till en verifikation, så bara en av"
      + " verifikationerna kan få det. Ett kontoutdrag som täcker flera transaktioner, eller en rättelse som vilar på originalets faktura, får en"
      + " egen kopia per verifikation: koppla en exakt kopia till den andra verifikationen, annars avvisa det som är fel."
    )
  # On another row already: this approval moves it. Only proposed there: the later approval does.
  outcome = (
    "godkänns det här flyttas underlaget hit och den andra transaktionen blir utan"
    if any(c.get("operation_id") is None for c in others)
    else "godkänns båda hamnar underlaget på den transaktion som godkänns sist"
  )
  return (
    f"Samma underlag är redan kopplat eller föreslaget: {places}. Ett underlag hör till ett köp och sitter på en banktransaktion i taget:"
    + f" {outcome}. Avvisa det som är fel. En faktura som betalats i flera delar: bokför transaktionerna var för sig och koppla en exakt kopia av"
    + " underlaget till den andra verifikationen."
  )
