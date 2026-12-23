"""Category and booking-template suggestions for a bank transaction (port of src/lib/transactions/category-suggestions.ts,
ported early by banking.api.02 for POST /transactions/suggest-categories).

A row suggestion is a BookingProposal (api.bookkeeping.proposal): 'rule' is a mapping rule that MATCHED this
transaction, 'recent' a template a rule points at (offered because it was used lately, not because anything matched),
'catalog' the keyword/MCC match, 'counterparty' the learned per-counterpart rule. Mapping-rule patterns are the
company's JS regexes, matched with JS semantics (compile_js_regex, case-insensitive).
"""

from collections.abc import Mapping, Sequence
from typing import Any, TypedDict

from api.bookkeeping.booking_templates import BOOKING_TEMPLATES, find_matching_templates, get_template_by_id, template_applies_to_form
from api.bookkeeping.category_mapping import get_expense_account_for_category
from api.bookkeeping.counterparty_templates import format_counterparty_name, normalize_counterparty_name, to_counterparty_template_id
from api.bookkeeping.proposal import proposal_from_template
from api.common.zod import compile_js_regex
from api.tax import service as tax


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
  aggregate under one key. merchant_name is null on card purchases, so the descriptor is the fallback identity."""
  raw = _trim(merchant_name) or _trim(descriptor)
  return normalize_counterparty_name(raw) if raw else ""


def build_merchant_history(rows: Sequence[Mapping[str, Any]]) -> MerchantHistoryMap:
  out: MerchantHistoryMap = {}
  for row in rows:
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
  """Whether a mapping rule's pattern (merchant, description, or MCC) hits this transaction (`new RegExp(p, 'i')`)."""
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
    if matches and rule.get("debit_account") and not rule.get("default_private"):
      # A rule booking on an account outside the fixed maps must still surface: fall back to the direction's generic
      # category instead of dropping the rule.
      mapped = _account_to_category(rule["debit_account"], amount)
      category = mapped if mapped is not None else ("expense_other" if amount < 0 else "income_other")
      if category not in seen:
        seen.add(category)
        suggestion: SuggestedCategory = {
          "category": category,
          "label": CATEGORY_LABELS.get(category) or category,
          "account": rule["debit_account"],
          "confidence": rule.get("confidence_score") or 0.8,
          "source": "mapping_rule",
        }
        reasons: list[str] = []
        if rule.get("source") == "user_description" and rule.get("user_description"):
          reasons.append(f"Matchad på din beskrivning: {rule['user_description']}")
        if not mapped:
          reasons.append(f"Regeln bokför på konto {rule['debit_account']} (utanför standardkategorierna)")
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

  # 3. Counterparty history: categories this merchant was booked as before.
  history_entries = sorted(((cat, count) for cat, count in merchant_history.items() if cat not in seen), key=lambda e: -e[1])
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


async def get_suggested_templates(
  transaction: Mapping[str, Any], entity_type: str | None = None, mapping_rules: Sequence[Mapping[str, Any]] | None = None
) -> list[dict[str, Any]]:
  """Suggested booking templates for a transaction, best first (at most 10): the company's matching rules, the
  templates its rules point at, then the catalog's keyword and MCC matches."""
  seen: set[str] = set()
  results: list[dict[str, Any]] = []
  direction = "expense" if transaction["amount"] < 0 else "income"

  # 0. The company's rules that match this row: the template the rule names, or the catalog template booking to the
  #    rule's account.
  if mapping_rules:
    for rule in mapping_rules:
      if not rule.get("is_active") or rule.get("default_private"):
        continue
      if not mapping_rule_matches(rule, transaction):
        continue
      template = get_template_by_id(rule["template_id"]) if rule.get("template_id") else None
      if template is None and rule.get("debit_account"):
        template = _template_for_account(rule["debit_account"], direction, entity_type)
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


def build_counterparty_suggestion(template: Mapping[str, Any], confidence: Any) -> dict[str, Any]:
  """A learned counterparty template as the suggestion the transaction modal renders under "Tidigare motparter",
  with every field the review dialog later reads (accounts, VAT, line pattern, dimensions)."""
  default_dimensions = template.get("default_dimensions")
  return {
    "template_id": to_counterparty_template_id(str(template["id"])),
    "source": "counterparty",
    "booking": {"kind": "counterparty", "counterparty_template_id": template["id"]},
    "seen_count": template.get("occurrence_count"),
    "rule_mode": template.get("mode"),
    "name_sv": format_counterparty_name(template["counterparty_name"]),
    "name_en": format_counterparty_name(template["counterparty_name"]),
    "group": "counterparty",
    "debit_account": template["debit_account"],
    "credit_account": template["credit_account"],
    "confidence": confidence,
    "description_sv": f"{template.get('occurrence_count')} tidigare bokföringar",
    "risk_level": "NONE",
    "requires_review": False,
    "line_pattern": template.get("line_pattern") if template.get("line_pattern") is not None else None,
    # Single-line templates book net expense + input VAT from this treatment; the review dialog needs it to preview
    # the same verifikation.
    "vat_treatment": template.get("vat_treatment") if template.get("vat_treatment") is not None else None,
    "default_dimensions": default_dimensions if default_dimensions and len(default_dimensions) > 0 else None,
  }
