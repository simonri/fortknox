"""Tier 1 of the auto-booking cascade: the deterministic candidate slate (port of src/lib/agent/categorize/candidates.ts).

The same proposals the transactions page and the MCP suggestion tool show, reduced to the accounts the tier-2 selector reasons
over. The assistant's own earlier read is left out, so the model never argues from itself. No model call."""

from collections.abc import Iterable, Mapping
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.proposal import slate_account

_SLATE_SOURCES: Final = {"counterparty": "counterparty_template", "rule": "mapping_rule", "precedent": "history"}


async def gather_candidates(session: AsyncSession, company_id: str, transaction: Mapping[str, Any], limit: int = 8) -> list[dict[str, Any]]:
  """gatherCandidates: at most `limit` candidates, one per account, highest confidence first."""
  # Imported here: the proposer reads the assistant's stored reads through api.agent.service.
  from api.transactions import propose

  found = await propose.propose_for_transactions(session, company_id, [transaction], with_reads=False)
  raw = [candidate_from_proposal(p) for p in found["proposals"].get(transaction["id"], []) if p["source"] not in ("assistant", "recent")]
  return _dedupe_by_account(raw)[:limit]


def candidate_from_proposal(p: Mapping[str, Any]) -> dict[str, Any]:
  """candidateFromProposal: `{account, label, vatTreatment, vatUnknown?, source, confidence, matchReason?}`. Unknown moms has no
  treatment: the review rate the proposal opens with is not one."""
  booking = p["booking"]
  unknown = bool(p.get("vat_unknown"))
  treatment = booking["vat_treatment"] if booking["kind"] == "account" else p.get("vat_treatment")
  return {
    "account": slate_account(p),
    "label": p["name_sv"],
    "vatTreatment": None if unknown else treatment,
    **({"vatUnknown": True} if unknown else {}),
    "source": _SLATE_SOURCES.get(p["source"], "pattern"),
    "confidence": p["confidence"],
    **({"matchReason": p["description_sv"]} if p.get("description_sv") else {}),
  }


def _dedupe_by_account(candidates: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
  best: dict[str, dict[str, Any]] = {}
  for candidate in candidates:
    existing = best.get(candidate["account"])
    if existing is None or candidate["confidence"] > existing["confidence"]:
      best[candidate["account"]] = candidate
  return sorted(best.values(), key=lambda c: c["confidence"], reverse=True)
