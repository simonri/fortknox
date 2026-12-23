"""The booking proposals for a batch of transactions (port of src/lib/transactions/propose.ts, ported early by
banking.api.02 for POST /transactions/suggest-categories).

The one place that asks every source: the transactions page, the assistant's candidate slate and the MCP suggestion
tool all call this, so a person, the model and Claude see the same recommendation with the same evidence. Order per
row: the company's learned counterpart first, then a mapping rule that matched, the assistant's stored read when at
least likely, the catalog's keyword and MCC matches, an unsure assistant read, and last templates a rule merely points
at (picker only). A weak counterpart match the stored read booked differently keeps its place but is marked contested, which
takes it off the row. A proposal the read puts in another reverse-charge box keeps its place and carries the read's box,
which sends it to a review (dispute_reverse_charge_box); so does a learned pair whose reverse-charge box nothing confirms
(reverse_charge_box_evidence). A payment to Skatteverket leads with the skattekonto, money another block already booked onto a
clearing account leads above everything, and a Stripe Managed Payments row gets no proposal at all.

For a company in BOOKING_PRECEDENT_COMPANY_IDS, a row no counterparty rule matches and no rule of the company's own proposes
for leads with how the company last booked that counterparty (source 'precedent', booking_precedent): first in the list,
ahead of the assistant, the catalog and a system default, and always into a review. A counterparty rule the company switched
off silences it, as it silences the rule; a payment to Skatteverket never gets one; a clearing proposal still leads above it.

An auto-learned mapping row of a counterparty rule the company switched off proposes nothing
(mapping_rules_beside_switched_off). For a company whose auto-learned mapping rows are not read
(reads_auto_learned_mapping_rules), such a row proposes nothing either; where one would have proposed, the assistant's
proposal carries replaces_learned_rule and never books without a review.

Last, a booking review rule (accounted#130 step 2) marks every proposal it matches review_blocked: it keeps its place, and
never books without a person's review (review_reason 'booking_blocked').
"""

from collections.abc import Mapping, Sequence
from typing import Any, TypedDict

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import service as agent
from api.bookkeeping import counterparty_templates
from api.bookkeeping.bank_leg import is_cash_ledger
from api.bookkeeping.booking_review_proposals import mark_blocked_proposals
from api.bookkeeping.booking_review_rules import load_active_booking_review_rules
from api.bookkeeping.booking_templates import get_template_by_id
from api.bookkeeping.mapping_engine import is_auto_learned_mapping_rule, mapping_rules_beside_switched_off, mapping_rules_read, reads_auto_learned_mapping_rules
from api.bookkeeping.proposal import books_swedish_input_vat, proposal_from_template, reverse_charge_boxes_of, slate_account
from api.bookkeeping.rows import pg_row
from api.bookkeeping.skatteverket_payment import is_skatteverket_payment
from api.cash_accounts import service as cash_accounts
from api.cash_accounts.card_ledger import is_card_ledger_account
from api.common.composition import clearing_proposals as clearing_composition
from api.common.switches.booking_precedent_switch import is_booking_precedent_enabled
from api.transactions.booking_precedent import load_booking_precedents, precedent_proposal
from api.transactions.category_suggestions import build_counterparty_suggestion, get_suggested_templates, matched_rule_proposals, row_proposal
from api.transactions.clearing_proposals import propose_clearings
from api.transactions.direct_booking import ASSISTANT_LIKELY, COUNTERPART_SEEN_FOR_DIRECT, DirectBookingSettings
from api.transactions.direct_booking_settings import read_direct_booking_settings
from api.transactions.managed_payments import is_managed_payments_row
from api.transactions.reverse_charge_box_evidence import mark_unconfirmed_reverse_charge_boxes

__all__ = ["BANK_PROPOSAL_RULES_REVISION", "Proposed", "bank_proposal_rules_revision", "propose_for_transactions", "row_proposal"]

BANK_PROPOSAL_RULES_REVISION = "bank-proposals.7"
"""The rules behind a bank line's suggestions, recorded with every decision as suggestion_log.rule_version. Bump by hand when
what propose_for_transactions offers for the same row changes on purpose: a source added or dropped, the order, the contest
or box-dispute rules."""


def bank_proposal_rules_revision(company_id: str) -> str:
  """bankProposalRulesRevision: the revision the proposals of this company come from: the common one, or with a suffix for a
  company in BOOKING_PRECEDENT_COMPANY_IDS, whose rows are proposed for by other rules (a precedent source, no auto-learned
  mapping rows). Bump the suffix when those rules change."""
  return f"{BANK_PROPOSAL_RULES_REVISION}+precedent.1" if is_booking_precedent_enabled(company_id) else BANK_PROPOSAL_RULES_REVISION


log = structlog.get_logger("transactions/propose")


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


def _accounts_of(template: Mapping[str, Any]) -> list[Any]:
  return [template.get("debit_account"), template.get("credit_account"), *(e.get("account") for e in template.get("line_pattern") or [])]


async def _switched_off_rows(session: AsyncSession, company_id: Any, transactions: Sequence[Mapping[str, Any]]) -> set[str] | None:
  """The rows a switched-off counterparty rule would match. A failed read answers None: no precedent is then offered at all,
  since none can be told from a silenced one."""
  try:
    return {str(i) for i in await counterparty_templates.find_switched_off_counterparty_rules(session, company_id, transactions)}
  except Exception as err:
    log.warning("switched-off counterparty rules read failed; no precedent is proposed", companyId=str(company_id), error=str(err))
    return None


async def _switched_off_by_name(session: AsyncSession, company_id: Any) -> dict[str, list[dict[str, Any]]]:
  """The switched-off counterparty rules by name. Best effort: a failed read leaves the learned rows as stored."""
  try:
    return await counterparty_templates.read_switched_off_rules_by_name(session, company_id)
  except Exception as err:
    log.warning("switched-off counterparty rules read failed; learned rows are read as stored", companyId=str(company_id), error=str(err))
    return {}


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
  stored_rules = [*company_rules, *global_rules]

  settings = await _rows(session, "SELECT entity_type, vat_registered FROM company_settings WHERE company_id = :c", {"c": company_id})
  entity_type = (settings[0].get("entity_type") if len(settings) == 1 else None) or None
  vat_registered = settings[0].get("vat_registered") if len(settings) == 1 else None

  # Batch counterparty template matching (1 DB query, in-memory matching).
  counterparty_matches = await counterparty_templates.find_counterparty_templates_batch(session, company_id, transactions)

  block_rules = await load_active_booking_review_rules(session, company_id)
  precedent_on = is_booking_precedent_enabled(str(company_id))
  switched_off_rows = await _switched_off_rows(session, company_id, transactions) if precedent_on else None
  switched_off_by_name = await _switched_off_by_name(session, company_id) if reads_auto_learned_mapping_rules(company_id) else {}

  # Without the company's auto-learned rows where they are not read; beside the switched-off counterparty rules, a learned
  # row whose rule was paused matches nothing.
  read_rules = mapping_rules_read(company_id, stored_rules)
  unread_rules = [] if len(read_rules) == len(stored_rules) else [r for r in stored_rules if is_auto_learned_mapping_rule(r)]
  mapping_rules = mapping_rules_beside_switched_off(read_rules, switched_off_by_name)

  # The rows an auto-learned rule that is no longer read would have proposed for: the assistant's read may take the row
  # there, but only into a review (replaces_learned_rule below).
  unread_rule_rows: set[str] = set()
  for tx in transactions:
    proposals[str(tx["id"])] = await get_suggested_templates(tx, entity_type, mapping_rules)
    if unread_rules and matched_rule_proposals(tx, entity_type, unread_rules):
      unread_rule_rows.add(str(tx["id"]))

  # A learned template can carry the ledger it was learned on. Its bank leg is first put on the transaction's own settlement
  # ledger, the rewrite the booking makes (crm#1046), so the review shows the account the verifikat will carry. Then the
  # rules guard_counter_legs applies at commit decide what the page is offered, so a suggestion is never shown that the
  # commit guard would refuse: a 19xx leg that is a TWIN of the transaction's own row is rewritten to the settlement
  # ledger (withheld if that leaves the settlement ledger against itself); a remaining 19xx leg in the orphaned set is
  # a counter-position orphan and the suggestion is withheld. The transaction's OWN settlement ledger is exempt.
  topology_loaded = False
  topology: cash_accounts.CounterLegTopology | None = None

  async def guard_learned_template(tmpl: Mapping[str, Any], tx: Mapping[str, Any]) -> Mapping[str, Any] | None:
    nonlocal topology_loaded, topology
    # A card-shaped ledger may be one of the company's cards: a template that still carries a card's 2890 on its bank leg is
    # bound like a 19xx one.
    if not any(is_cash_ledger(a) or is_card_ledger_account(a) for a in _accounts_of(tmpl)):
      return tmpl
    if not topology_loaded:
      topology = await cash_accounts.load_counter_leg_topology(session, company_id)
      topology_loaded = True
    if not topology:
      return tmpl
    context = topology.context_for(tx.get("cash_account_id"))
    settlement_ledger, twins = context.settlement_ledger, context.twins

    guarded = (
      counterparty_templates.bind_template_to_settlement_account(tmpl, tx["amount"], settlement_ledger, topology.card_ledgers) if settlement_ledger else tmpl
    )
    if settlement_ledger and any(a in twins for a in _accounts_of(guarded)):

      def rewrite(a: Any) -> Any:
        return settlement_ledger if a in twins else a

      guarded = {
        **guarded,
        "debit_account": rewrite(guarded.get("debit_account")),
        "credit_account": rewrite(guarded.get("credit_account")),
        "line_pattern": [{**entry, "account": rewrite(entry.get("account"))} for entry in guarded["line_pattern"]]
        if guarded.get("line_pattern")
        else guarded.get("line_pattern"),
      }
      if guarded["debit_account"] == settlement_ledger and guarded["credit_account"] == settlement_ledger:
        return None

    orphan_hit = any(is_cash_ledger(a) and a != settlement_ledger and a in topology.orphaned for a in _accounts_of(guarded))
    return None if orphan_hit else guarded

  for tx in transactions:
    match = counterparty_matches.get(str(tx["id"]))
    if not match:
      continue
    template = await guard_learned_template(match.template, tx)
    if not template:
      continue
    # Read off the stored template, as the booking reads it: money in from a counterpart learned as a cost is shown as the
    # refund it books as.
    suggestion = build_counterparty_suggestion(
      template,
      match.confidence,
      direction_mismatch=counterparty_templates.contradicts_learned_direction(match.template, tx["amount"]),
      amount=tx["amount"],
      entity_type=entity_type,
      vat_registered=vat_registered,
    )
    proposals[str(tx["id"])] = [suggestion, *(proposals.get(str(tx["id"])) or [])]

  # A learned pair that books reverse charge stores no box and books the EU-service default: unless its cost account or the
  # company's posted bookings of the counterparty confirm that box, it asks (reverse_charge_box_unconfirmed).
  await mark_unconfirmed_reverse_charge_boxes(session, company_id, transactions, proposals)

  # How the company last booked the counterparty, for the rows no counterparty rule matches (active or switched off) and no
  # rule of the company's own proposes for: first on the row, never a rule. One read for all of them; best effort.
  if precedent_on and switched_off_rows is not None:
    unmatched = [
      tx
      for tx in transactions
      if str(tx["id"]) not in counterparty_matches
      and str(tx["id"]) not in switched_off_rows
      and not any(p["source"] == "rule" and p.get("rule_own") for p in proposals.get(str(tx["id"])) or [])
    ]
    try:
      precedents = await load_booking_precedents(session, company_id, unmatched) if unmatched else {}
    except Exception as err:
      log.warning("booking precedents read failed; the list stands without them", companyId=str(company_id), error=str(err))
      precedents = {}
    for tx in unmatched:
      precedent = precedent_proposal(tx, precedents.get(str(tx["id"])) or [], entity_type)
      if precedent:
        proposals[str(tx["id"])] = [precedent, *(proposals.get(str(tx["id"])) or [])]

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
        if str(tx["id"]) in unread_rule_rows:
          suggestion = {**suggestion, "replaces_learned_rule": True}
        proposals[str(tx["id"])] = merge_assistant_suggestion(proposals.get(str(tx["id"])) or [], suggestion)
      match = counterparty_matches.get(str(tx["id"]))
      if match:
        proposals[str(tx["id"])] = contest_counterpart(proposals.get(str(tx["id"])) or [], match.match_method, match.template, read)
      proposals[str(tx["id"])] = dispute_reverse_charge_box(proposals.get(str(tx["id"])) or [], read)

  for tx in transactions:
    proposals[str(tx["id"])] = lead_with_skattekonto(proposals.get(str(tx["id"])) or [], tx)

  # Best effort, like the reads: the list never waits on a failed proposer.
  try:
    clearings = await propose_clearings(session, company_id, transactions, clearing_composition.CLEARING_PROPOSERS, log)
  except Exception as err:
    log.warning("clearing proposals failed; the list stands without them", error=str(err))
    clearings = {}
  for tx_id, clearing in clearings.items():
    proposals[tx_id] = lead_with_clearing(proposals.get(tx_id) or [], clearing)

  if block_rules:
    for tx in transactions:
      proposals[str(tx["id"])] = mark_blocked_proposals(proposals.get(str(tx["id"])) or [], tx, block_rules)

  # A row of a sale Stripe made as the seller (Managed Payments): every proposal above would be a guess. The person, or the
  # agent, decides.
  for tx in transactions:
    if is_managed_payments_row(tx):
      proposals[str(tx["id"])] = []

  return {"proposals": proposals, "assistant_reads": assistant_reads, "direct_booking": direct_booking}


def lead_with_clearing(proposals: Sequence[dict[str, Any]], clearing: dict[str, Any]) -> list[dict[str, Any]]:
  """leadWithClearing: a clearing proposal leads the row's list. The money is already booked onto the clearing account, so a
  learned counterpart, the catalog or the assistant booking it as revenue would count it twice. The others stay below it for
  the picker."""
  return [clearing, *(p for p in proposals if p["template_id"] != clearing["template_id"])]


def merge_assistant_suggestion(proposals: Sequence[dict[str, Any]], suggestion: dict[str, Any]) -> list[dict[str, Any]]:
  """mergeAssistantSuggestion: where the assistant's suggestion sits among the row's others. A rule, a counterpart and the
  company's own earlier booking come first, then the assistant when it is at least likely, then the catalog's keyword
  matches, then an unsure assistant last."""
  rest = [p for p in proposals if p["source"] != "assistant"]
  if suggestion["confidence"] < ASSISTANT_LIKELY:
    return [*rest, suggestion]
  at = next((i for i, p in enumerate(rest) if p["source"] not in ("rule", "counterparty", "precedent")), len(rest))
  return [*rest[:at], suggestion, *rest[at:]]


# The catalog template that books a bank line on the skattekonto (Insättning skattekonto, 1630).
_SKATTEKONTO_DEPOSIT_TEMPLATE_ID = "financial_tax_account"


def lead_with_skattekonto(proposals: Sequence[dict[str, Any]], tx: Mapping[str, Any]) -> list[dict[str, Any]]:
  """leadWithSkattekonto: a payment to Skatteverket leads with the booking on the skattekonto, whatever the keywords, a
  learned counterpart or the assistant ranked first. The bank line only ever touches the skattekonto account, and the taxes
  it pays are booked from the skattekontoutdrag (crm#1275).

  A rule of the company's own that books there keeps the lead, with its auto-booking; otherwise the catalog template does,
  which always goes to a review. The other proposals stay below it for the picker. The template names 1630; the booking puts
  it on the company's skattekonto account (2012 for an enskild firma that runs it there)."""
  if not is_skatteverket_payment(tx):
    return list(proposals)
  lead = next((p for p in proposals if p["source"] == "rule" and p["template_id"] == _SKATTEKONTO_DEPOSIT_TEMPLATE_ID), None)
  if lead is None:
    template = get_template_by_id(_SKATTEKONTO_DEPOSIT_TEMPLATE_ID)
    if template is None:
      return list(proposals)
    lead = proposal_from_template(template, "catalog", template["auto_match_confidence"])
  return [lead, *(p for p in proposals if p["template_id"] != _SKATTEKONTO_DEPOSIT_TEMPLATE_ID)]


def _is_weak_counterpart_match(match_method: str, template: Mapping[str, Any]) -> bool:
  """isWeakCounterpartMatch: the row does not carry the counterpart's own name (the token and fuzzy tiers), or the company has
  booked that counterpart fewer times than it takes to call it a habit. A rule the person set to book on its own, matched by
  name, is an instruction and never weak."""
  if match_method in ("token_subset", "fuzzy"):
    return True
  if template.get("mode") == "auto":
    return False
  return template["occurrence_count"] < COUNTERPART_SEEN_FOR_DIRECT


def contest_counterpart(proposals: Sequence[dict[str, Any]], match_method: str, template: Mapping[str, Any], read: Mapping[str, Any]) -> list[dict[str, Any]]:
  """contestCounterpart: the stored read as a check on the counterpart match, never a replacement for it. When the match is
  weak and the read had that very counterpart on its slate and still booked the row on another account, the two disagree and
  neither is the row's recommendation: the match is marked contested, which row_proposal and books_without_review honour, and
  stays in the list for the picker, the review and an agent. A read that found nothing, or never saw the counterpart,
  contests nothing."""
  if not read.get("account") or not _is_weak_counterpart_match(match_method, template):
    return list(proposals)

  def contested(p: dict[str, Any]) -> dict[str, Any]:
    if p["source"] != "counterparty":
      return p
    account = slate_account(p)
    saw_it = any(c.get("source") == "counterparty_template" and c.get("account") == account for c in read.get("candidates") or [])
    return {**p, "contested": True} if saw_it and read["account"] != account else p

  return [contested(p) for p in proposals]


def dispute_reverse_charge_box(proposals: Sequence[dict[str, Any]], read: Mapping[str, Any]) -> list[dict[str, Any]]:
  """disputeReverseChargeBox: the stored read as a check on the reverse-charge box (accounted#37). When the read says which
  box the purchase belongs in (ruta 21, a service from another EU country, or ruta 22, one from outside the EU) and a
  proposal books another, the proposal carries the read's box (read_reverse_charge_kind). It stays the row's recommendation,
  but books_without_review never books it from the row, and the review opens on the read's box with the proposal's one click
  away. The box depends on which company invoices, which is on the invoice: a counterpart learned as one pair never learned
  it, and a catalog keyword names a vendor, not the company that bills. A read that names no box disputes nothing.

  A proposal that books the purchase with Swedish ingående moms (2641) where the read names a box disputes the same way
  (crm#1498): a seller abroad charges Swedish moms only when registered for it here, and that is on the invoice. A proposal
  that books neither (no moms, a non-registered company's exempt booking) is left alone."""
  kind = read.get("reverse_charge_kind") if read.get("vat_treatment") == "reverse_charge" else None
  if not kind:
    return list(proposals)

  def disputed(p: dict[str, Any]) -> bool:
    if p["source"] in ("assistant", "manual"):
      return False
    boxes = reverse_charge_boxes_of(p)
    return any(k != kind for k in boxes) if boxes else books_swedish_input_vat(p)

  return [{**p, "read_reverse_charge_kind": kind} if disputed(p) else p for p in proposals]
