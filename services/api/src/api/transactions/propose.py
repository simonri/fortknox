"""The booking proposals for a batch of transactions (port of src/lib/transactions/propose.ts, ported early by
banking.api.02 for POST /transactions/suggest-categories).

The one place that asks every source: the transactions page, the assistant's candidate slate and the MCP suggestion
tool all call this, so a person, the model and Claude see the same recommendation with the same evidence. Order per
row: the company's learned counterpart first, then a mapping rule that matched, the assistant's stored read when at
least likely, the catalog's keyword and MCC matches, an unsure assistant read, and last templates a rule merely points
at (picker only).
"""

from collections.abc import Mapping, Sequence
from typing import Any, TypedDict

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import service as agent
from api.bookkeeping import counterparty_templates
from api.bookkeeping.rows import pg_row
from api.cash_accounts import service as cash_accounts
from api.common.zod import compile_js_regex
from api.transactions.category_suggestions import build_counterparty_suggestion, get_suggested_templates, row_proposal
from api.transactions.direct_booking import DirectBookingSettings, rule_review_flags
from api.transactions.direct_booking_settings import read_direct_booking_settings

__all__ = ["Proposed", "propose_for_transactions", "row_proposal"]

_CASH_LEDGER = compile_js_regex(r"^19\d{2}$")


class Proposed(TypedDict):
  proposals: dict[str, list[dict[str, Any]]]
  # Fresh stored reads by transaction id, so a review opens with the assistant's line.
  assistant_reads: dict[str, dict[str, Any]]
  # The company's one-click switch, read with the proposals: what every surface passes to reviewReason beside a proposal.
  direct_booking: DirectBookingSettings


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  """A PostgREST list read: its rows, or [] on an error (the TS read `data ?? []`)."""
  try:
    async with session.begin_nested():
      return [pg_row(r) for r in (await session.execute(text(sql), params)).mappings().all()]
  except DBAPIError:
    return []


def _is_cash_ledger(account: Any) -> bool:
  return bool(account) and isinstance(account, str) and _CASH_LEDGER.search(account) is not None


async def propose_for_transactions(session: AsyncSession, company_id: Any, transactions: Sequence[Mapping[str, Any]], *, with_reads: bool = True) -> Proposed:
  proposals: dict[str, list[dict[str, Any]]] = {}
  assistant_reads: dict[str, dict[str, Any]] = {}
  direct_booking = await read_direct_booking_settings(session, company_id)
  if not transactions:
    return {"proposals": proposals, "assistant_reads": assistant_reads, "direct_booking": direct_booking}

  # The company's own rules plus the global (null-company) defaults.
  company_rules = await _rows(
    session, "SELECT * FROM mapping_rules WHERE company_id = :c AND is_active = true ORDER BY priority DESC NULLS FIRST", {"c": company_id}
  )
  global_rules = await _rows(session, "SELECT * FROM mapping_rules WHERE company_id IS NULL AND is_active = true ORDER BY priority DESC NULLS FIRST", {})
  mapping_rules = [*company_rules, *global_rules]

  settings = await _rows(session, "SELECT entity_type FROM company_settings WHERE company_id = :c", {"c": company_id})
  entity_type = (settings[0].get("entity_type") if len(settings) == 1 else None) or None

  # Batch counterparty template matching (1 DB query, in-memory matching).
  counterparty_matches = await counterparty_templates.find_counterparty_templates_batch(session, company_id, transactions)

  for tx in transactions:
    proposals[str(tx["id"])] = await get_suggested_templates(tx, entity_type, mapping_rules)

  # A learned template can carry the ledger it was learned on. The rules guard_counter_legs applies at commit decide
  # what the page is offered: a 19xx leg that is a TWIN of the transaction's own row is rewritten to the settlement
  # ledger (withheld if that leaves the settlement ledger against itself); a remaining 19xx leg in the orphaned set is
  # a counter-position orphan and the suggestion is withheld. The transaction's OWN settlement ledger is exempt.
  topology_loaded = False
  topology: cash_accounts.CounterLegTopology | None = None

  async def guard_learned_template(tmpl: Mapping[str, Any], tx: Mapping[str, Any]) -> Mapping[str, Any] | None:
    nonlocal topology_loaded, topology
    accounts = [
      a for a in (tmpl.get("debit_account"), tmpl.get("credit_account"), *(e.get("account") for e in tmpl.get("line_pattern") or [])) if _is_cash_ledger(a)
    ]
    if not accounts:
      return tmpl
    if not topology_loaded:
      topology = await cash_accounts.load_counter_leg_topology(session, company_id)
      topology_loaded = True
    if not topology:
      return tmpl
    context = topology.context_for(tx.get("cash_account_id"))
    settlement_ledger, twins = context.settlement_ledger, context.twins

    guarded = tmpl
    if settlement_ledger and any(a in twins for a in accounts):

      def rewrite(a: Any) -> Any:
        return settlement_ledger if a in twins else a

      guarded = {
        **tmpl,
        "debit_account": rewrite(tmpl.get("debit_account")),
        "credit_account": rewrite(tmpl.get("credit_account")),
        "line_pattern": [{**entry, "account": rewrite(entry.get("account"))} for entry in tmpl["line_pattern"]]
        if tmpl.get("line_pattern")
        else tmpl.get("line_pattern"),
      }
      if guarded["debit_account"] == settlement_ledger and guarded["credit_account"] == settlement_ledger:
        return None

    remaining = [
      a
      for a in (guarded.get("debit_account"), guarded.get("credit_account"), *(e.get("account") for e in guarded.get("line_pattern") or []))
      if _is_cash_ledger(a)
    ]
    orphan_hit = any(a != settlement_ledger and a in topology.orphaned for a in remaining)
    return None if orphan_hit else guarded

  for tx in transactions:
    match = counterparty_matches.get(str(tx["id"]))
    if not match:
      continue
    template = await guard_learned_template(match["template"], tx)
    if not template:
      continue
    # The rule's own say goes along: the page books in one click what these flags and the evidence allow.
    suggestion = {**build_counterparty_suggestion(template, match["confidence"]), **rule_review_flags(template)}
    proposals[str(tx["id"])] = [suggestion, *(proposals.get(str(tx["id"])) or [])]

  # The assistant's stored reads: a fresh one with an account joins the row's proposals, and the read itself goes
  # along so the review opens with it. Best effort: the list never waits on this table.
  if with_reads:
    try:
      reads = await agent.load_reads(session, company_id, [str(t["id"]) for t in transactions])
    except Exception:
      reads = {}
    for tx in transactions:
      read = reads.get(str(tx["id"]))
      if not read or not agent.read_is_fresh(read, dict(tx)):
        continue
      assistant_reads[str(tx["id"])] = read
      suggestion = agent.assistant_suggestion_from_read(read, dict(tx), entity_type)
      if suggestion:
        proposals[str(tx["id"])] = agent.merge_assistant_suggestion(proposals.get(str(tx["id"])) or [], suggestion)

  return {"proposals": proposals, "assistant_reads": assistant_reads, "direct_booking": direct_booking}


# Head of propose.ts not ported yet (platform.api.09 needs it for api.common.composition.bank_line_suggestions)


def bank_proposal_rules_revision(company_id: str) -> str:
  """propose.ts bankProposalRulesRevision at f55bc8614. Stub (PLAN 4.10)."""
  from api.common.port_stub import PortStub

  raise PortStub("src/lib/transactions/propose.ts:bankProposalRulesRevision")
