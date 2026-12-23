"""Category and booking-template suggestions for a bank transaction (port of src/lib/transactions/category-suggestions.ts,
ported early by banking.api.02 for POST /transactions/suggest-categories).

A row suggestion is a BookingProposal (api.bookkeeping.proposal): 'rule' is a mapping rule that MATCHED this
transaction, 'recent' a template a rule points at (offered because it was used lately, not because anything matched),
'catalog' the keyword/MCC match, 'counterparty' the learned per-counterpart rule. Mapping-rule patterns are the
company's JS regexes, matched with JS semantics (compile_js_regex, case-insensitive).
"""

from collections.abc import Mapping, Sequence
from typing import Any, TypedDict

from api.bookkeeping.bank_leg import is_cash_ledger, mapping_rule_account
from api.bookkeeping.booking_templates import BOOKING_TEMPLATES, find_matching_templates, get_template_by_id, template_applies_to_form
from api.bookkeeping.category_mapping import get_expense_account_for_category
from api.bookkeeping.counterparty_template_format import format_counterparty_name, to_counterparty_template_id
from api.bookkeeping.counterparty_templates import mapping_pattern_names_counterparty, names_counterparty, normalize_counterparty_name, reviews_unknown_vat
from api.bookkeeping.proposal import account_proposal, category_for_account, proposal_from_template, slate_account, with_unknown_vat
from api.bookkeeping.skatteverket_payment import is_skatteverket_payment
from api.common.zod import compile_js_regex
from api.tax import service as tax
from api.transactions.direct_booking import rule_review_flags


class _SuggestedCategoryRequired(TypedDict):
  category: str
  label: str
  account: str | None
  confidence: float
  source: str  # 'mapping_rule' | 'pattern' | 'history'


class SuggestedCategory(_SuggestedCategoryRequired, total=False):
  match_reason: str


CATEGORY_LABELS: dict[str, str] = {
  "income_services": "Tjänster",
  "income_products": "Produkter",
  "income_other": "Övriga intäkter",
  "expense_equipment": "Utrustning",
  "expense_software": "Programvara",
  "expense_travel": "Resor",
  "expense_office": "Kontor",
  "expense_marketing": "Marknadsföring",
  "expense_professional_services": "Konsulter",
  "expense_education": "Utbildning",
  "expense_representation": "Representation",
  "expense_consumables": "Material",
  "expense_vehicle": "Bil & drivmedel",
  "expense_telecom": "Telefon & internet",
  "expense_bank_fees": "Bankavgift",
  "expense_card_fees": "Kortavgift",
  "expense_currency_exchange": "Valutaväxling",
  "expense_other": "Övrigt",
}

# Counterparty-keyed history: normalized merchant name -> category counts, built once per request from the caller's
# recent categorized transactions.
type MerchantHistoryMap = dict[str, dict[str, int]]


def _trim(value: Any) -> str:
  return (value or "").strip()


def _normalize_merchant_key(merchant_name: str | None, descriptor: str | None = None) -> str:
  """History keys share the counterparty-template normalization, so card descriptors and clean merchant names
  aggregate under one key. merchant_name is null on card purchases, so the descriptor is the fallback identity.

  A text that names no one ("INTERNET BET 1") has no key, as it has no learned counterpart: one key pooled the tags of
  every such payment and offered them for the next one (crm#1920)."""
  raw = _trim(merchant_name) or _trim(descriptor)
  if not raw or not names_counterparty(raw):
    return ""
  key = normalize_counterparty_name(raw)
  return key if len(key) >= 2 else ""


def build_merchant_history(rows: Sequence[Mapping[str, Any]]) -> MerchantHistoryMap:
  """`is_booked` is the row's own answer to "does a live verifikat book it". A row that says no is not counted: its tag
  outlives a verifikat reversed from the ledger (crm#1920)."""
  out: MerchantHistoryMap = {}
  for row in rows:
    if row.get("is_booked") is False:
      continue
    descriptor = row.get("original_description") if row.get("original_description") is not None else row.get("description")
    key = _normalize_merchant_key(row.get("merchant_name"), descriptor)
    if not key or not row.get("category"):
      continue
    bucket = out.get(key) or {}
    bucket[row["category"]] = (bucket.get(row["category"]) or 0) + 1
    out[key] = bucket
  return out


def merchant_history_for(history: MerchantHistoryMap, merchant_name: str | None, descriptor: str | None = None) -> dict[str, int]:
  key = _normalize_merchant_key(merchant_name, descriptor)
  return (history.get(key) or {}) if key else {}


def mapping_rule_matches(rule: Mapping[str, Any], transaction: Mapping[str, Any]) -> bool:
  """Whether a mapping rule's pattern (merchant, description, or MCC) hits this transaction (`new RegExp(p, 'i')`).
  A rule on a merchant text that names no one ("INSÄTTNING") hits nothing, as in the mapping engine (crm#1707)."""
  if rule.get("merchant_pattern") and not mapping_pattern_names_counterparty(rule["merchant_pattern"]):
    return False
  if rule.get("merchant_pattern") and transaction.get("merchant_name"):
    if compile_js_regex(rule["merchant_pattern"], ignore_case=True).search(transaction["merchant_name"]):
      return True
  if rule.get("description_pattern"):
    if compile_js_regex(rule["description_pattern"], ignore_case=True).search(str(transaction.get("description"))):
      return True
  if rule.get("mcc_codes") and transaction.get("mcc_code"):
    if transaction["mcc_code"] in rule["mcc_codes"]:
      return True
  return False


def _account_to_category(account: str, amount: Any) -> str | None:
  """Reverse-lookup: the category of a BAS account. Unknown accounts return None so the caller can tell a mapped
  account from a custom one."""
  if amount > 0:
    return {"3001": "income_services", "3900": "income_other"}.get(account) or None
  expense_map = {
    "5410": "expense_equipment",
    "5420": "expense_software",
    "5460": "expense_consumables",
    "5611": "expense_vehicle",
    "5800": "expense_travel",
    "5010": "expense_office",
    "5910": "expense_marketing",
    "6071": "expense_representation",
    "6072": "expense_representation",
    "6200": "expense_telecom",
    "6530": "expense_professional_services",
    "6570": "expense_bank_fees",
    "6991": "expense_other",
    "7960": "expense_currency_exchange",
  }
  return expense_map.get(account) or None


def get_suggested_categories(
  transaction: Mapping[str, Any], mapping_rules: Sequence[Mapping[str, Any]], merchant_history: Mapping[str, int]
) -> list[SuggestedCategory]:
  """Suggested categories for a transaction: mapping rules, pattern matching, and THIS counterparty's history (never a
  company-wide frequency map: an empty result is the honest answer)."""
  suggestions: list[SuggestedCategory] = []
  seen: set[str] = set()
  amount = transaction["amount"]

  # 1. Mapping rules (highest confidence)
  for rule in mapping_rules:
    if not rule.get("is_active"):
      continue
    matches = mapping_rule_matches(rule, transaction)
    rule_account = mapping_rule_account(rule)
    if matches and rule_account and not rule.get("default_private"):
      # A rule booking on an account outside the fixed maps must still surface: fall back to the direction's generic
      # category instead of dropping the rule.
      mapped = _account_to_category(rule_account, amount)
      category = mapped if mapped is not None else ("expense_other" if amount < 0 else "income_other")
      if category not in seen:
        seen.add(category)
        suggestion: SuggestedCategory = {
          "category": category,
          "label": CATEGORY_LABELS.get(category) or category,
          "account": rule_account,
          "confidence": rule.get("confidence_score") or 0.8,
          "source": "mapping_rule",
        }
        reasons: list[str] = []
        if rule.get("source") == "user_description" and rule.get("user_description"):
          reasons.append(f"Matchad på din beskrivning: {rule['user_description']}")
        if not mapped:
          reasons.append(f"Regeln bokför på konto {rule_account} (utanför standardkategorierna)")
        if reasons:
          suggestion["match_reason"] = ". ".join(reasons)
        suggestions.append(suggestion)

  # 2. Pattern matching from expense-warnings
  pattern_match = tax.suggest_category(transaction["description"])
  if pattern_match and pattern_match not in seen:
    seen.add(pattern_match)
    suggestions.append(
      {
        "category": pattern_match,
        "label": CATEGORY_LABELS.get(pattern_match) or pattern_match,
        "account": get_expense_account_for_category(pattern_match),
        "confidence": 0.6,
        "source": "pattern",
      }
    )

  # 3. Counterparty history: categories this merchant was booked as before. A payment to Skatteverket books on the
  #    skattekonto by rule (lead_with_skattekonto), never by habit (crm#1275, crm#1920).
  history: Mapping[str, int] = {} if is_skatteverket_payment(transaction) else merchant_history
  history_entries = sorted(((cat, count) for cat, count in history.items() if cat not in seen), key=lambda e: -e[1])
  for cat, count in history_entries:
    if len(suggestions) >= 4:
      break
    # Only the relevant direction (expense for negative, income for positive).
    if amount < 0 and not cat.startswith("expense_"):
      continue
    if amount > 0 and not cat.startswith("income_"):
      continue
    seen.add(cat)
    suggestions.append(
      {
        "category": cat,
        "label": CATEGORY_LABELS.get(cat) or cat,
        "account": get_expense_account_for_category(cat),
        # 1 previous booking -> 0.56, capped at 0.85.
        "confidence": min(0.85, 0.5 + count * 0.06),
        "source": "history",
        "match_reason": f"Bokförd {count} gång{'' if count == 1 else 'er'} tidigare för denna motpart",
      }
    )

  return sorted(suggestions, key=lambda s: -s["confidence"])[:4]


# ── Template suggestions ──────────────────────────────────────────────────────────────────────────────────────────


def get_recently_used_templates(
  mapping_rules: Sequence[Mapping[str, Any]], entity_type: str | None = None, direction: str | None = None
) -> list[dict[str, Any]]:
  """Templates the company's rules point at, highest confidence first, as 'recent' proposals (at most 5)."""
  seen: set[str] = set()
  results: list[dict[str, Any]] = []
  ordered = sorted((r for r in mapping_rules if r.get("is_active") and r.get("template_id")), key=lambda r: -(r.get("confidence_score") or 0))
  for rule in ordered:
    if not rule.get("template_id") or rule["template_id"] in seen:
      continue
    seen.add(rule["template_id"])
    template = get_template_by_id(rule["template_id"])
    if not template:
      continue
    if entity_type and not template_applies_to_form(template, entity_type):  # type: ignore[arg-type]
      continue
    if direction and template["direction"] != direction and template["direction"] != "transfer":
      continue
    # Used lately, not matched: below any keyword match, and never the row's chip (row_proposal skips it).
    results.append(proposal_from_template(template, "recent", 0.1))
    if len(results) >= 5:
      break
  return results


def _template_for_account(account: str, direction: str, entity_type: str | None) -> Any:
  """The catalog template that books to this account in this direction, if one does."""
  for t in BOOKING_TEMPLATES:
    if (
      (t["direction"] == direction or t["direction"] == "transfer")
      and (t["debit_account"] if direction == "expense" else t["credit_account"]) == account
      and (not entity_type or template_applies_to_form(t, entity_type))  # type: ignore[arg-type]
    ):
      return t
  return None


def matched_rule_proposals(transaction: Mapping[str, Any], entity_type: str | None, mapping_rules: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """matchedRuleProposals: the proposals of the mapping rules that match this row, one per template, in the rules' order:
  the template the rule names, or the catalog template booking to the rule's account. A rule that matches but resolves to
  no template proposes nothing."""
  seen: set[str] = set()
  results: list[dict[str, Any]] = []
  direction = "expense" if transaction["amount"] < 0 else "income"
  for rule in mapping_rules:
    if not rule.get("is_active") or rule.get("default_private"):
      continue
    if not mapping_rule_matches(rule, transaction):
      continue
    # A rule whose account is a bank ledger (a transfer between own accounts) names no catalog template: every template
    # that books to the bank on its other side is other money, a loan, an owner's deposit or share capital.
    rule_account = mapping_rule_account(rule)
    template = get_template_by_id(rule["template_id"]) if rule.get("template_id") else None
    if template is None and rule_account and not is_cash_ledger(rule_account):
      template = _template_for_account(rule_account, direction, entity_type)
    if not template or template["id"] in seen:
      continue
    seen.add(template["id"])
    results.append(
      {
        **proposal_from_template(template, "rule", max(rule.get("confidence_score") or 0, 0.9)),
        "rule_own": bool(rule.get("company_id")),
        "rule_requires_review": bool(rule.get("requires_review")),
        "requires_review": bool(template["requires_review"] or rule.get("requires_review")),
      }
    )
  return results


async def get_suggested_templates(
  transaction: Mapping[str, Any], entity_type: str | None = None, mapping_rules: Sequence[Mapping[str, Any]] | None = None
) -> list[dict[str, Any]]:
  """Suggested booking templates for a transaction, best first (at most 10): the company's matching rules, the
  templates its rules point at, then the catalog's keyword and MCC matches."""
  direction = "expense" if transaction["amount"] < 0 else "income"

  # 0. The company's rules that match this row
  results = matched_rule_proposals(transaction, entity_type, mapping_rules) if mapping_rules else []
  seen = {r["template_id"] for r in results}

  # 1. Templates the company's rules point at, used lately
  if mapping_rules:
    for r in get_recently_used_templates(mapping_rules, entity_type, direction):
      if r["template_id"] not in seen:
        seen.add(r["template_id"])
        results.append(r)

  # 2. Keyword + MCC matching (always available)
  for m in find_matching_templates(transaction, entity_type):  # type: ignore[arg-type]
    if m["template"]["id"] not in seen:
      seen.add(m["template"]["id"])
      results.append(proposal_from_template(m["template"], "catalog", m["confidence"]))  # type: ignore[arg-type]

  return sorted(results, key=lambda s: -s["confidence"])[:10]


def row_proposal(suggestions: Sequence[Mapping[str, Any]] | None) -> Mapping[str, Any] | None:
  """The suggestion a row wears as its chip and books from: the first one that matched the row itself. A template merely
  used lately is a picker convenience, not a recommendation. Neither is a weak counterpart match the assistant's read booked
  differently (contested): the row then recommends nothing, and what follows the match is not moved up in its place."""
  first = next((s for s in suggestions or () if s["source"] != "recent"), None)
  return None if first is not None and first.get("contested") else first


def build_counterparty_suggestion(
  template: Mapping[str, Any],
  confidence: Any,
  *,
  direction_mismatch: bool = False,
  amount: Any = None,
  entity_type: str | None = None,
  vat_registered: bool | None = None,
) -> dict[str, Any]:
  """A learned counterparty template as the suggestion the transaction modal renders under "Tidigare motparter",
  with every field the review dialog later reads (accounts, VAT, line pattern, dimensions).

  `direction_mismatch` (contradictsLearnedDirection, decided by the caller on the stored template, as the booking decides
  it): the row's money moves against the template's learned direction, likely a refund. The legs are shown mirrored, as
  the booking mirrors them, and it never books without a review (crm#1598). `amount` is the row's signed amount: a
  template with unknown moms is proposed on its account in the row's direction."""
  if amount is not None and reviews_unknown_vat(template, vat_registered):
    return _unknown_vat_proposal(template, confidence, amount, entity_type, direction_mismatch)
  proposal = _counterparty_proposal(template, confidence, vat_registered)
  if not direction_mismatch:
    return proposal
  return {
    **proposal,
    "debit_account": proposal["credit_account"],
    "credit_account": proposal["debit_account"],
    "description_sv": _refund_description(template),
    "requires_review": True,
    "direction_mismatch": True,
  }


def _unknown_vat_proposal(template: Mapping[str, Any], confidence: Any, amount: Any, entity_type: str | None, direction_mismatch: bool) -> dict[str, Any]:
  """A learned counterpart whose moms is no one rate (reviews_unknown_vat), as the booking on its account the review books
  with the underlag's moms. Its own replay books no moms line for that moms, and the review of a template booking cannot
  state one: proposed as the template, Bokför booked the row without moms."""
  learned = _counterparty_proposal(template, confidence)
  account = slate_account(learned)
  proposal = account_proposal(
    {
      "id": learned["template_id"],
      "source": "counterparty",
      "account": account,
      "label": learned["name_sv"],
      "category": category_for_account(account, entity_type, template.get("category")),
      "vat_treatment": None,
      "amount": amount,
      "confidence": confidence,
      "description": learned["description_sv"],
    }
  )
  return with_unknown_vat(
    {
      **proposal,
      "seen_count": learned["seen_count"],
      "rule_mode": learned["rule_mode"],
      **({"template_version": learned["template_version"]} if "template_version" in learned else {}),
      **rule_review_flags(template),
      "group": "counterparty",
      "risk_level": learned["risk_level"],
      "default_dimensions": learned["default_dimensions"],
      # The account books in the row's direction already; the refund is said.
      **({"description_sv": _refund_description(template), "direction_mismatch": True} if direction_mismatch else {}),
    }
  )


def _refund_description(template: Mapping[str, Any]) -> str:
  """What a learned counterpart says of a row that moves against its direction."""
  return f"{template.get('occurrence_count')} tidigare bokföringar åt andra hållet: trolig återbetalning"


def _counterparty_proposal(template: Mapping[str, Any], confidence: Any, vat_registered: bool | None = None) -> dict[str, Any]:
  default_dimensions = template.get("default_dimensions")
  # Moms of no one rate: the template books none of its own, so the underlag's moms is stated in a review, never assumed
  # to be none. A company known not to be VAT-registered books no moms at all.
  vat_unknown = reviews_unknown_vat(template, vat_registered)
  return {
    "template_id": to_counterparty_template_id(str(template["id"])),
    "source": "counterparty",
    "booking": {"kind": "counterparty", "counterparty_template_id": template["id"]},
    "seen_count": template.get("occurrence_count"),
    "rule_mode": template.get("mode"),
    **({"template_version": template["version"]} if template.get("version") is not None else {}),
    **rule_review_flags(template),
    "name_sv": format_counterparty_name(template["counterparty_name"]),
    "name_en": format_counterparty_name(template["counterparty_name"]),
    "group": "counterparty",
    "debit_account": template["debit_account"],
    "credit_account": template["credit_account"],
    "confidence": confidence,
    "description_sv": f"{template.get('occurrence_count')} tidigare bokföringar",
    "risk_level": "NONE",
    "requires_review": vat_unknown,
    **({"vat_unknown": True} if vat_unknown else {}),
    "line_pattern": template.get("line_pattern"),
    # Single-line templates book net expense + input VAT from this treatment; the review dialog needs it to preview
    # the same verifikation.
    "vat_treatment": None if template.get("vat_treatment") == "unknown" else template.get("vat_treatment"),
    "default_dimensions": default_dimensions if default_dimensions and len(default_dimensions) > 0 else None,
  }
