"""The purchase category of invoice-inbox items, computed when they are read (port of
src/lib/categories/inbox-purchase-category.ts, ported early by purchasing.delta.06). Nothing is stored except what a
person said: their choice on the item (extracted_data.purchaseCategory) and their instruction for a supplier
(suppliers.default_purchase_category), both written by api.documents.inbox_purchase_category. The proposal is derived
from the reading and the company's booked history each time, so it improves as the history does and never goes stale.

Evidence gathered for propose_purchase_category, for a whole page of items in at most three queries: the matched
supplier's instruction; the counterparty's learned template (categorization_templates), matched on the supplier name
exactly (alias or normalized key, never fuzzy), with its dominant cost account and clean hits; the suggested account (the
lines' own accountSuggestion when they agree on one, else the matched supplier's default_expense_account); the reading.

A failed read never fails the item read it enriches: the category is a hint, so the item answers without one. The item's
detail read also answers the alternatives the picker offers beside the proposal, from the same evidence.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any, Literal, TypedDict

from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.counterparty_templates import (
  is_settlement_account,
  legacy_template_direction,
  names_counterparty,
  normalize_counterparty_name,
  pattern_direction,
  pattern_replay_plan,
)
from api.common.invariants.account_number import is_account_number
from api.common.logger import create_logger
from api.common.zod import ZodModel, js_trim
from api.documents import repository
from api.supplier_invoices.propose_purchase_category import (
  CounterpartyEvidence,
  PurchaseCategoryAlternative,
  PurchaseCategoryExtraction,
  PurchaseCategoryInput,
  PurchaseCategoryLevel,
  PurchaseCategorySource,
  propose_purchase_category,
  purchase_category_alternatives,
)
from api.supplier_invoices.purchase_categories import PURCHASE_CATEGORY_VERSION, PurchaseCategoryCode
from api.supplier_invoices.purchase_category_override import read_purchase_category_override

log = create_logger("inbox-purchase-category")

# What an inbox read answers as purchase_category: a PurchaseCategoryProposal with the taxonomy `version` of its code.
type InboxPurchaseCategory = dict[str, Any]


def person_words_on(channel_context: Any) -> str | None:
  """A person's own words about this one underlag, as the chat that delivered it kept them: the photo's caption, a note,
  the typed answer to a context or representation question. None for none. Only their presence is read: what they say is
  the person's to weigh."""
  if not isinstance(channel_context, Mapping):
    return None

  def answer(value: Any) -> Any:
    return value.get("raw_answer") if isinstance(value, Mapping) else None

  said = (
    channel_context.get("caption"),
    channel_context.get("user_note"),
    answer(channel_context.get("context_answer")),
    answer(channel_context.get("representation")),
  )
  words = [js_trim(w) for w in said if isinstance(w, str) and js_trim(w)]
  return "\n".join(words) if words else None


# ── Templates ─────────────────────────────────────────────────────────────────────────────────────────────────────

_TEMPLATES = """
  SELECT counterparty_name, counterparty_aliases, debit_account, credit_account, line_pattern, occurrence_count, corrections, source
    FROM categorization_templates WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND is_active
"""


def template_purchase_account(template: Mapping[str, Any]) -> str | None:
  """The account a learned purchase template books its cost on: the debit side of a single-line template, or the largest
  cost line of a multi-line pattern (the reverse-charge basis pair set aside). None for income and transfer templates and
  for a pattern whose cost lines tie."""
  pattern = template.get("line_pattern")
  if not isinstance(pattern, list) or not pattern:
    debit = template["debit_account"]
    return debit if legacy_template_direction(debit, template["credit_account"]) == "expense" else None
  if pattern_direction(pattern) != "expense":
    return None
  by_account: dict[str, float] = {}
  for entry in pattern_replay_plan(pattern).entries:
    account = entry["account"]
    if entry.get("type") != "business" or entry.get("side") != "debit" or is_settlement_account(account):
      continue
    by_account[account] = by_account.get(account, 0.0) + float(entry.get("ratio") or 0)
  ranked = sorted(by_account.items(), key=lambda a: -a[1])
  if not ranked or (len(ranked) > 1 and ranked[0][1] == ranked[1][1]):
    return None
  return ranked[0][0]


def _counterparty_evidence(template: Mapping[str, Any]) -> CounterpartyEvidence | None:
  # A system default is a guess the company never booked, not history.
  if template.get("source") == "sni_default":
    return None
  account = template_purchase_account(template)
  if not account:
    return None
  return {"account": account, "cleanHits": max(0, (template.get("occurrence_count") or 0) - (template.get("corrections") or 0))}


def _warn_unread(company_id: Any, error: Mapping[str, Any]) -> None:
  # The category is a hint: without the evidence the reading alone decides.
  log.warn("purchase category evidence could not be read", {"companyId": str(company_id), "error": error.get("message")})


async def _load_templates(session: AsyncSession, company_id: Any, names: list[str], alias_keys: list[str]) -> list[dict[str, Any]]:
  if not names:
    return []
  named = await repository.fetch(session, _TEMPLATES + " AND counterparty_name = ANY(CAST(:names AS text[]))", {"c": str(company_id), "names": names})
  aliased = await repository.fetch(session, _TEMPLATES + " AND counterparty_aliases && CAST(:keys AS text[])", {"c": str(company_id), "keys": alias_keys})
  error = named.error or aliased.error
  if error is not None:
    _warn_unread(company_id, error)
    return []
  return [*named.rows, *aliased.rows]


async def _load_supplier_defaults(session: AsyncSession, company_id: Any, supplier_ids: list[str]) -> dict[str, dict[str, Any]]:
  if not supplier_ids:
    return {}
  read = await repository.fetch(
    session,
    """
      SELECT id, default_expense_account, default_purchase_category FROM suppliers
       WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND id = ANY(CAST(:ids AS uuid[]))
    """,
    {"c": str(company_id), "ids": supplier_ids},
  )
  if read.error is not None:
    _warn_unread(company_id, read.error)
    return {}
  return {str(row["id"]): row for row in read.rows}


# ── Readings ──────────────────────────────────────────────────────────────────────────────────────────────────────


def _string(record: Any, key: str) -> str | None:
  value = record.get(key) if isinstance(record, Mapping) else None
  return value if isinstance(value, str) else None


@dataclass(frozen=True, slots=True)
class _Reading:
  supplier_name: str | None
  extraction: PurchaseCategoryExtraction
  line_account: str | None


def _read_reading(extracted: Mapping[str, Any]) -> _Reading:
  supplier_name = js_trim(_string(extracted.get("supplier"), "name") or "") or None
  raw = extracted.get("lineItems")
  lines = raw if isinstance(raw, list) else []
  suggestions = {a for a in (_string(line, "accountSuggestion") for line in lines) if a is not None and is_account_number(a)}

  def line_total(line: Any) -> Any:
    total = line.get("lineTotal") if isinstance(line, Mapping) else None
    return total if isinstance(total, (int, float, Decimal)) and not isinstance(total, bool) else None

  return _Reading(
    supplier_name=supplier_name,
    line_account=next(iter(suggestions)) if len(suggestions) == 1 else None,
    extraction={
      "documentKind": _string(extracted, "documentKind"),
      "merchantCategory": _string(extracted, "merchantCategory"),
      "lineItems": [{"description": _string(line, "description"), "lineTotal": line_total(line)} for line in lines],
      "supplierName": supplier_name,
    },
  )


@dataclass(frozen=True, slots=True)
class _Pending:
  item_id: str
  supplier_id: str | None
  channel_context: Any
  reading: _Reading | None
  key: str | None
  override: PurchaseCategoryCode | None


async def _read_inputs(
  session: AsyncSession, company_id: Any, rows: Sequence[Mapping[str, Any]], *, evidence_under_choice: bool
) -> dict[str, PurchaseCategoryInput | None]:
  """The evidence for each row's proposal, keyed by row id; None for a row with nothing to go on. A person's choice on
  the item needs no evidence for the proposal, so it is read only when asked (`evidence_under_choice`: the picker's
  alternatives, which say what the system would answer without it)."""
  out: dict[str, PurchaseCategoryInput | None] = {}
  pending: list[_Pending] = []
  for row in rows:
    item_id = str(row["id"])
    supplier_id = str(row["matched_supplier_id"]) if row.get("matched_supplier_id") else None
    extracted = row.get("extracted_data")
    override = read_purchase_category_override(extracted)
    if override and not evidence_under_choice:
      out[item_id] = {"override": override}
      continue
    if not isinstance(extracted, Mapping):
      # Nothing to read, but the matched supplier may carry an instruction.
      if supplier_id:
        pending.append(_Pending(item_id, supplier_id, row.get("channel_context"), None, None, None))
      else:
        out[item_id] = None
      continue
    reading = _read_reading(extracted)
    name = reading.supplier_name
    key = normalize_counterparty_name(name) if name and names_counterparty(name) else None
    pending.append(_Pending(item_id, supplier_id, row.get("channel_context"), reading, key if key and len(key) >= 2 else None, override))
  if not pending:
    return out

  names = list(dict.fromkeys(p.key for p in pending if p.key))
  alias_keys = list(dict.fromkeys(k for p in pending if p.key and p.reading and p.reading.supplier_name for k in (p.key, p.reading.supplier_name.lower())))
  # Read apart, so a failed history read never drops a person's instruction.
  templates = await _load_templates(session, company_id, names, alias_keys)
  # Every matched supplier: its instruction outranks the reading, and its default account stands in when the lines
  # suggest none.
  suppliers = await _load_supplier_defaults(session, company_id, list(dict.fromkeys(p.supplier_id for p in pending if p.supplier_id)))

  # A real counterparty_name wins over an alias, as in counterparty matching.
  by_name = {t["counterparty_name"]: t for t in templates}
  by_alias: dict[str, dict[str, Any]] = {}
  for t in templates:
    for alias in t.get("counterparty_aliases") or []:
      by_alias.setdefault(alias, t)

  for p in pending:
    supplier = suppliers.get(p.supplier_id) if p.supplier_id else None
    instruction = (supplier.get("default_purchase_category") or None) if supplier else None
    note = person_words_on(p.channel_context)
    if p.reading is None:
      out[p.item_id] = {"supplierInstruction": instruction, "personNote": note}
      continue
    template = None
    if p.key and p.reading.supplier_name:
      template = by_alias.get(p.reading.supplier_name.lower()) or by_name.get(p.key) or by_alias.get(p.key)
    out[p.item_id] = {
      "override": p.override,
      "supplierInstruction": instruction,
      "personNote": note,
      "counterparty": _counterparty_evidence(template) if template else None,
      "extraction": p.reading.extraction,
      "suggestedAccount": p.reading.line_account or ((supplier.get("default_expense_account") or None) if supplier else None),
    }
  return out


def _inbox_proposal(input_: PurchaseCategoryInput | None) -> InboxPurchaseCategory | None:
  proposal = propose_purchase_category(input_) if input_ else None
  return {**proposal, "version": PURCHASE_CATEGORY_VERSION} if proposal else None


async def resolve_inbox_purchase_categories(
  session: AsyncSession, company_id: Any, rows: Sequence[Mapping[str, Any]]
) -> dict[str, InboxPurchaseCategory | None]:
  """The purchase category of each row ({id, extracted_data, matched_supplier_id, channel_context}), keyed by row id.
  Rows without a reading, or with nothing to go on, map to None."""
  inputs = await _read_inputs(session, company_id, rows, evidence_under_choice=False)
  return {str(row["id"]): _inbox_proposal(inputs.get(str(row["id"]))) for row in rows}


class InboxPurchaseCategoryChoices(TypedDict):
  """One item's purchase category as the picker reads it."""

  # What purchase_category answers on any read.
  proposal: InboxPurchaseCategory | None
  # What else the evidence points to, best first, never the proposal.
  alternatives: list[PurchaseCategoryAlternative]


async def resolve_inbox_purchase_category_choices(session: AsyncSession, company_id: Any, row: Mapping[str, Any]) -> InboxPurchaseCategoryChoices:
  """One item's proposal and the alternatives a person choosing by hand is offered: the item's detail read. Unlike a page
  read it reads the evidence under a person's choice too, so the alternatives can say what the system would answer
  without it."""
  input_ = (await _read_inputs(session, company_id, [row], evidence_under_choice=True)).get(str(row["id"]))
  return {"proposal": _inbox_proposal(input_), "alternatives": purchase_category_alternatives(input_) if input_ else []}


class InboxPurchaseCategorySchema(ZodModel):
  """What the underlag bought, computed when read; null when the evidence is ambiguous. Not a booking: the account stays the booking's."""

  # The contract of purchase_category on an inbox read (v1 and MCP). Its texts, the docstring too, are published as is.
  code: Annotated[
    PurchaseCategoryCode,
    Field(
      description='What was bought: a stable taxonomy code, e.g. "expense.software.saas". Its first two segments are the '
      + 'business-event category it belongs to (expense.software).'
    ),
  ]
  source: Annotated[
    PurchaseCategorySource,
    Field(
      description="The evidence it rests on: a person's choice for this item, a person's instruction for the matched supplier (set with every_time), "
      + "the counterparty's booked history, a suggested account, the merchant kind or the document's lines."
    ),
  ]
  level: Annotated[
    PurchaseCategoryLevel,
    Field(
      description="Ditt val = a person chose it, for this item or for every item from the supplier; "
      + "Stark = clean booked history, alone or agreeing with the document; Trolig = the document or one account points to it."
    ),
  ]
  version: Annotated[
    Literal[PURCHASE_CATEGORY_VERSION],  # type: ignore[valid-type]
    Field(description="Taxonomy version of the code."),
  ]
