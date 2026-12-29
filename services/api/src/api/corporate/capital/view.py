"""The capital events as every door answers them (port of src/lib/bolaget/capital/view.ts): names and masked identities only
(never a personnummer), qualified ids, numbers as numbers. The dashboard page, the v1 read and the MCP read share it."""

from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext
from api.corporate import people
from api.corporate.capital.capital_changes import load_capital_changes
from api.corporate.capital.contributions import load_contributions
from api.corporate.capital.dividends import load_distributions, load_dividends
from api.corporate.capital.types import CAPITAL_CHANGE_LABELS_SV
from api.corporate.types import RegisterParty

_DIVIDEND_FIELDS = (
  "decided_on",
  "decided_by",
  "origin",
  "status",
  "amount_per_share",
  "total_amount",
  "record_date",
  "record_date_basis",
  "payment_date",
  "paid_on",
  "source_account",
  "prudence_confirmed",
  "decision_id",
  "decision_entry_id",
  "payout_entry_id",
  "note",
)
_CONTRIBUTION_FIELDS = (
  "promised_on",
  "amount",
  "conditional",
  "repays_contribution_id",
  "decided_on",
  "decided_by",
  "decision_id",
  "counter_account",
  "journal_entry_id",
  "status",
  "note",
)
_CHANGE_FIELDS = (
  "decided_on",
  "decided_by",
  "decision_id",
  "share_count",
  "share_capital_amount",
  "price_per_share",
  "premium_amount",
  "source_account",
  "purpose",
  "target_account",
  "registered_on",
  "payment_entry_id",
  "registration_entry_id",
  "status",
)


def _identity(party: RegisterParty | None) -> str | None:
  if party is None:
    return None
  return party["org_number"] if party["kind"] == "company" else party["personnummer_masked"]


async def load_capital_view(ctx: OperationContext) -> dict[str, Any]:
  dividends = await load_dividends(ctx.session, ctx.company_id)
  contributions = await load_contributions(ctx)
  changes = await load_capital_changes(ctx)
  distributions = await load_distributions(ctx.session, ctx.company_id, [d["id"] for d in dividends])
  party_ids = [
    *(row["party_id"] for rows in distributions.values() for row in rows),
    *(c["party_id"] for c in contributions),
    *(a["party_id"] for c in changes for a in c["allotments"] if a.get("party_id")),
  ]
  parties = await people.load_register_parties(ctx.session, ctx.company_id, party_ids)

  def holder(party_id: str, kind_key: str = "kind") -> dict[str, Any]:
    party = parties.get(party_id)
    return {
      "party_id": party_id,
      "name": party["name"] if party else "",
      kind_key: party["kind"] if party else "person",
      "identity": _identity(party),
      "has_personnummer": bool(party["personnummer_masked"]) if party and party["kind"] == "person" else None,
    }

  def allotment(row: dict[str, Any]) -> dict[str, Any]:
    party_id = row.get("party_id")
    party = parties.get(party_id) if party_id else None
    return {
      "party_id": party_id,
      "name": (party["name"] if party else "") if party_id else row.get("name") or "",
      "share_count": row["share_count"],
      "amount": row.get("amount"),
      "share_register_event_id": row.get("share_register_event_id"),
    }

  return {
    "dividends": [
      {
        "dividend_id": d["id"],
        **{field: d[field] for field in _DIVIDEND_FIELDS},
        "holders": [{**holder(r["party_id"]), "share_count": r["share_count"], "amount": r["amount"]} for r in distributions.get(d["id"], [])],
      }
      for d in dividends
    ],
    "contributions": [
      {
        "shareholder_contribution_id": c["id"],
        "kind": c["kind"],
        **holder(c["party_id"], "holder_kind"),
        **{field: c[field] for field in _CONTRIBUTION_FIELDS},
      }
      for c in contributions
    ],
    "capital_changes": [
      {
        "capital_change_id": c["id"],
        "kind": c["kind"],
        "kind_label": CAPITAL_CHANGE_LABELS_SV[c["kind"]],
        **{field: c[field] for field in _CHANGE_FIELDS},
        "allotments": [allotment(a) for a in c["allotments"]],
        "note": c["note"],
      }
      for c in changes
    ],
  }
