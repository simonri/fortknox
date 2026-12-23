"""Covering-set proposals for bank rows nothing explains 1:1 (port of src/lib/reconciliation/covering-set-candidate.ts,
ported early by reconciliation.api.01): a set of unlinked verifikat whose bank legs sum exactly to the row (#2293),
found by invoicing's detectExplainingVoucherSets (its stub until invoicing lands, RULINGS 14).

Never auto-applied: the unattended sweep persists and applies 1:1 matches only. A person confirms a set, per row or with
use_proposals, which reads bucket `proposed` as the listing does (items.read_proposed_bank_rows, crm#1668); either way it
is the ordinary 1:N link (link_transaction_to_vouchers), which revalidates every slice at link time."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.invoices import service as invoicing

log = create_logger("reconciliation.covering-set-candidate")

COVERING_SET_SAME_DATE_CONFIDENCE = 0.95
COVERING_SET_WINDOW_CONFIDENCE = 0.85


def covering_set_proposal(found: dict[str, Any]) -> dict[str, Any]:
  """coveringSetProposal: an ExplainingVoucherSet as a ReconciliationProposal led by its first verifikat."""
  first = found["vouchers"][0]
  descriptions = [(v.get("description") or "").strip() for v in found["vouchers"]]
  return {
    "journal_entry_id": first["journal_entry_id"],
    "voucher_number": first.get("voucher_number"),
    "voucher_series": first.get("voucher_series"),
    "entry_date": first["entry_date"],
    "description": " + ".join(d for d in descriptions if d),
    "entry_status": "posted",
    "confidence": COVERING_SET_SAME_DATE_CONFIDENCE if found.get("same_date") else COVERING_SET_WINDOW_CONFIDENCE,
    "reasons": ["exact_sum_same_date" if found.get("same_date") else "exact_sum_within_window"],
    "vouchers": [
      {
        "journal_entry_id": v["journal_entry_id"],
        "voucher_number": v.get("voucher_number"),
        "voucher_series": v.get("voucher_series"),
        "entry_date": v["entry_date"],
        "description": v.get("description") or "",
        "amount": v["amount"],
      }
      for v in found["vouchers"]
    ],
  }


async def propose_covering_sets(session: AsyncSession, company_id: Any, account: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
  """proposeCoveringSets: transaction id -> proposal, SEK accounts only. A failed search costs only the proposals (the
  TS's catch), logged."""
  proposals: dict[str, dict[str, Any]] = {}
  if not rows or (account.get("currency") or "SEK") != "SEK":
    return proposals
  try:
    async with session.begin_nested():
      sets = await invoicing.detect_explaining_voucher_sets(
        session,
        {
          "companyId": str(company_id),
          "bankAccountNumber": account["ledger_account"],
          "transactions": [{"id": r["id"], "date": r["date"], "amount": r["amount"], "currency": r.get("currency")} for r in rows],
        },
      )
    for transaction_id, found in sets.items():
      proposals[transaction_id] = covering_set_proposal(found)
  except Exception as err:
    log.warn(
      "covering-set proposals skipped",
      {"companyId": str(company_id), "entityType": "cash_account", "details": {"account": account["ledger_account"], "message": str(err)}},
    )
  return proposals
