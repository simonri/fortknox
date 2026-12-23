"""One booking proposal, whoever made it (port of lib/bookkeeping/proposal.ts).

Every source that can say how a transaction books (a rule that matched, a learned counterpart, the catalog's keywords,
the assistant's read, or the person picking) produces a BookingProposal, and every surface consumes it: the row chip,
the review dialog, the row's direct booking, the assistant's candidate slate and the MCP suggestion tool. `booking`
is the one field that decides how it posts, exactly one of the shapes the categorize API accepts:

  {kind: 'template', template_id, category}             a catalog template (the server books its lines)
  {kind: 'counterparty', counterparty_template_id}      a learned counterpart rule
  {kind: 'account', account, vat_treatment, category}   one business account with an explicit VAT treatment

Proposals are plain dicts with the TS's keys (they reach the client and the MCP tool as JSON); a key the TS left
undefined is left out. Pure data and pure functions over the static catalog.
"""

from collections.abc import Mapping
from typing import Any, Literal

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.bookkeeping.bank_leg import is_cash_ledger
from api.bookkeeping.booking_templates import get_template_by_id
from api.bookkeeping.category_mapping import get_default_account_for_category, get_default_vat_treatment_for_category
from api.bookkeeping.proposal_lines import resolve_template_accounts_for_entity
from api.bookkeeping.template_group_colors import TemplateHue, account_hue, template_group_hue
from api.bookkeeping.template_library import is_library_template_id
from api.bookkeeping.vat_entries import (
  DEFAULT_REVERSE_CHARGE_KIND,
  ReverseChargeKind,
  reverse_charge_kind_for_basis_account,
  reverse_charge_kind_for_supplier_type,
)

type ProposalSource = Literal["rule", "recent", "catalog", "counterparty", "assistant", "manual", "clearing", "precedent"]


def _nn(value: Any, fallback: Any) -> Any:
  """`value ?? fallback`."""
  return fallback if value is None else value


def business_account(p: Mapping[str, Any]) -> str:
  """The leg that is not the bank: what the chip, the assistant and Claude call "the account"."""
  return p["credit_account"] if p["debit_account"].startswith("19") else p["debit_account"]


def slate_account(p: Mapping[str, Any]) -> str:
  """The account a proposal stands for on the assistant's candidate slate: the first business line of a learned pattern,
  otherwise the leg that is not the bank."""
  business = next((line for line in (p.get("line_pattern") or []) if line.get("type") == "business"), None)
  account = business.get("account") if business else None
  return account if account is not None else business_account(p)


def proposal_hue(p: Mapping[str, Any]) -> TemplateHue:
  return template_group_hue(p["group"]) if p["booking"]["kind"] == "template" else account_hue(business_account(p))


def proposal_from_template(template: Mapping[str, Any], source: ProposalSource, confidence: float = 1) -> dict[str, Any]:
  """A catalog template as a proposal. Library templates (no catalog entry server-side) book as their account."""
  if is_library_template_id(template["id"]):
    booking: dict[str, Any] = {
      "kind": "account",
      "account": business_account(template),
      "vat_treatment": _nn(template.get("vat_treatment"), "exempt"),
      "category": template["fallback_category"],
    }
  else:
    booking = {"kind": "template", "template_id": template["id"], "category": template["fallback_category"]}
  return {
    "template_id": template["id"],
    "source": source,
    "booking": booking,
    "name_sv": template["name_sv"],
    "name_en": template["name_en"],
    "group": template["group"],
    "debit_account": template["debit_account"],
    "credit_account": template["credit_account"],
    "confidence": confidence,
    "description_sv": template["description_sv"],
    "risk_level": template["risk_level"],
    "requires_review": template["requires_review"],
    "vat_treatment": template.get("vat_treatment"),
  }


def account_proposal(input_: Mapping[str, Any]) -> dict[str, Any]:
  """One account against the bank: the assistant's pick, or an account the person chose.

  input_: id, source, account, label, category, vat_treatment (None takes the category's default, else 'exempt'),
  amount, confidence?, description?, has_underlag?
  """
  vat = _nn(_nn(input_.get("vat_treatment"), get_default_vat_treatment_for_category(input_["category"])), "exempt")
  amount = input_["amount"]
  proposal: dict[str, Any] = {
    "template_id": input_["id"],
    "source": input_["source"],
    "booking": {"kind": "account", "account": input_["account"], "vat_treatment": vat, "category": input_["category"]},
    "name_sv": input_["label"],
    "name_en": input_["label"],
    "group": "account",
    "debit_account": input_["account"] if amount < 0 else "1930",
    "credit_account": "1930" if amount < 0 else input_["account"],
    "confidence": input_["confidence"] if input_.get("confidence") is not None else 1,
    "description_sv": input_["description"] if input_.get("description") is not None else "",
    "risk_level": "LOW",
    "requires_review": False,
    "vat_treatment": vat,
  }
  if input_.get("has_underlag") is not None:
    proposal["has_underlag"] = input_["has_underlag"]
  return proposal


UNKNOWN_VAT_REVIEW_TREATMENT = "standard_25"
"""The rate a proposal whose moms is unknown (vat_unknown) opens its review with. Not a reading of the moms: a rate-based
moms line is what the review replaces with the underlag's moms, and the person states the moms before it books."""


def with_unknown_vat(p: Mapping[str, Any]) -> dict[str, Any]:
  """An account proposal whose moms is unknown: booked through a review with the underlag's moms, never with none and
  never without a person."""
  if p["booking"]["kind"] != "account":
    return dict(p)
  booking = {k: v for k, v in p["booking"].items() if k != "reverse_charge_kind"}
  return {
    **p,
    "booking": {**booking, "vat_treatment": UNKNOWN_VAT_REVIEW_TREATMENT},
    "vat_treatment": UNKNOWN_VAT_REVIEW_TREATMENT,
    "requires_review": True,
    "vat_unknown": True,
  }


def _category_fallback(amount: Any) -> str:
  return "expense_other" if amount < 0 else "income_other"


def with_account(p: Mapping[str, Any], account: str, vat_treatment: str, amount: Any) -> dict[str, Any]:
  """The same proposal with the account or VAT the person changed in the review."""
  category = _category_fallback(amount) if p["booking"]["kind"] == "counterparty" else p["booking"]["category"]
  return {
    **p,
    "booking": {"kind": "account", "account": account, "vat_treatment": vat_treatment, "category": category},
    "debit_account": account if amount < 0 else "1930",
    "credit_account": "1930" if amount < 0 else account,
    "vat_treatment": vat_treatment,
    "line_pattern": None,
  }


def categorize_body_for(p: Mapping[str, Any], extras: Mapping[str, Any] | None = None) -> dict[str, Any]:
  """The body POST /transactions/{id}/categorize books this proposal with. extras: dimensions, vatAmount, inboxItemId.
  A counterpart sends no vat_amount (the server would ignore it)."""
  extras = extras or {}
  dims = {"dimensions": extras["dimensions"]} if extras.get("dimensions") else {}
  vat_amount = {"vat_amount": extras["vatAmount"]} if extras.get("vatAmount") is not None else {}
  inbox = {"inbox_item_id": extras["inboxItemId"]} if extras.get("inboxItemId") else {}
  booking = p["booking"]
  if booking["kind"] == "template":
    return {"is_business": True, "category": booking["category"], "template_id": booking["template_id"], **dims, **vat_amount, **inbox}
  if booking["kind"] == "counterparty":
    return {"is_business": True, "counterparty_template_id": booking["counterparty_template_id"], **dims, **inbox}
  return {
    "is_business": True,
    "category": booking["category"],
    "account_override": booking["account"],
    "vat_treatment": booking["vat_treatment"],
    **dims,
    **vat_amount,
    **inbox,
  }


def preview_input_for(p: Mapping[str, Any], ctx: Mapping[str, Any]) -> dict[str, Any]:
  """The verifikat the proposal books, as the proposal_lines input (ProposalLinesInput) the engine mirror computes
  lines from. ctx: amount, amountSek, entityType?"""
  base: dict[str, Any] = {"amount": ctx["amount"], "amountSek": ctx["amountSek"], "entityType": ctx.get("entityType")}
  booking = p["booking"]
  if booking["kind"] == "counterparty":
    if p.get("line_pattern"):
      # Engine parity for the money leg: the settlement books on the learned template's legacy pair (raw accounts).
      return {**base, "linePattern": p["line_pattern"], "templateDebitAccount": p["debit_account"], "templateCreditAccount": p["credit_account"]}
    # Legacy single pair: VAT from the learned treatment on expenses only.
    return {
      **base,
      "templateDebitAccount": p["debit_account"],
      "templateCreditAccount": p["credit_account"],
      "templateVatTreatment": p.get("vat_treatment"),
      "counterpartyLegacy": True,
    }
  if booking["kind"] == "template":
    t = get_template_by_id(booking["template_id"])
    if t:
      # Static templates carry AB-specific accounts; the engine substitutes them at booking.
      accounts = resolve_template_accounts_for_entity(t, ctx.get("entityType"))
      return {
        **base,
        "templateDebitAccount": accounts["debitAccount"] if accounts["debitAccount"] is not None else t["debit_account"],
        "templateCreditAccount": accounts["creditAccount"] if accounts["creditAccount"] is not None else t["credit_account"],
        "templateVatRate": t["vat_rate"],
        "templateVatTreatment": t["vat_treatment"],
        "templateSupplierType": t.get("reverse_charge_supplier_type"),
      }
  account = booking["account"] if booking["kind"] == "account" else business_account(p)
  category = booking["category"] if booking["kind"] == "account" else _category_fallback(ctx["amount"])
  vat = booking["vat_treatment"] if booking["kind"] == "account" else _nn(p.get("vat_treatment"), "exempt")
  return {**base, "category": category, "accountOverride": account, "vatTreatment": vat}


def template_behind(p: Mapping[str, Any]) -> Any:
  """The catalog template behind a proposal, when it has one."""
  return get_template_by_id(p["booking"]["template_id"]) if p["booking"]["kind"] == "template" else None


def reverse_charge_boxes_of(p: Mapping[str, Any]) -> list[ReverseChargeKind]:
  """The boxes a proposal reports its reverse-charge basis in (ruta 20-24), as its booking posts them: a learned
  pattern's basis accounts (4515, 4535, 4531 and so on). Otherwise the cost account itself when it is a basis account,
  else the box the booking names, else EU services, the engine's default: a counterpart learned as one pair stores no
  supplier country, so its box was never learned. Empty when the proposal books no reverse charge. A cost account whose
  own momskod is a reverse-charge purchase settles its box at booking and is not seen here."""
  booking = p["booking"]
  if booking["kind"] == "counterparty" and p.get("line_pattern"):
    found = [reverse_charge_kind_for_basis_account(line["account"]) for line in p["line_pattern"] if line.get("type") == "business"]
    return list(dict.fromkeys(basis["kind"] for basis in found if basis))
  if _booked_vat_treatment(p) != "reverse_charge":
    return []
  own = reverse_charge_kind_for_basis_account(booking["account"] if booking["kind"] == "account" else business_account(p))
  if own:
    return [own["kind"]]
  if booking["kind"] == "account":
    return [_nn(booking.get("reverse_charge_kind"), DEFAULT_REVERSE_CHARGE_KIND)]
  template = template_behind(p)
  if template and template.get("reverse_charge_supplier_type"):
    return [reverse_charge_kind_for_supplier_type(template["reverse_charge_supplier_type"])]
  return [DEFAULT_REVERSE_CHARGE_KIND]


_SWEDISH_INPUT_VAT_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "input_vat")


_SWEDISH_RATES = frozenset({"standard_25", "reduced_12", "reduced_6"})


def books_swedish_input_vat(p: Mapping[str, Any]) -> bool:
  """True when the proposal books a purchase with Swedish ingående moms: a learned pattern's debit moms line on 2641,
  otherwise a Swedish rate as the booking's treatment. Money in (the bank on the debit leg) is never one."""
  if is_cash_ledger(p["debit_account"]):
    return False
  if p["booking"]["kind"] == "counterparty" and p.get("line_pattern"):
    return any(line.get("type") == "vat" and line.get("side") == "debit" and line.get("account") == _SWEDISH_INPUT_VAT_ACCOUNT for line in p["line_pattern"])
  return _booked_vat_treatment(p) in _SWEDISH_RATES


def _booked_vat_treatment(p: Mapping[str, Any]) -> Any:
  """The treatment a proposal without a learned pattern books: the account booking's, else the catalog template's, else
  the proposal's own."""
  if p["booking"]["kind"] == "account":
    return p["booking"]["vat_treatment"]
  template = template_behind(p)
  return _nn(template["vat_treatment"] if template else None, p.get("vat_treatment"))


def why_key_for(p: Mapping[str, Any]) -> dict[str, Any]:
  """The i18n key (tx_quick_review) and values for the one-line why."""
  source = p.get("source")
  if source == "rule":
    return {"key": "rec_why_rule"}
  if source == "counterparty":
    return {"key": "rec_why_counterparty", "values": {"count": p["seen_count"] if p.get("seen_count") is not None else 1}}
  if source == "catalog":
    return {"key": "rec_why_catalog"}
  if source == "recent":
    return {"key": "rec_why_recent"}
  if source == "assistant":
    return {"key": "rec_why_assistant_doc" if p.get("has_underlag") else "rec_why_assistant_row"}
  return {"key": "rec_why_manual"}


_ACCOUNT_CATEGORIES = (
  "expense_equipment",
  "expense_software",
  "expense_travel",
  "expense_office",
  "expense_marketing",
  "expense_professional_services",
  "expense_representation",
  "expense_consumables",
  "expense_vehicle",
  "expense_telecom",
  "expense_bank_fees",
  "expense_currency_exchange",
  "expense_other",
  "income_services",
  "income_products",
  "income_other",
)


def category_for_account(account: str, entity_type: str | None = None, preferred: str | None = None) -> str:
  """The category the categorize API books under for an account someone named."""
  if preferred and preferred != "uncategorized":
    return preferred
  for c in _ACCOUNT_CATEGORIES:
    # The mapping needs a definite entity type; without one the sole trader default.
    if get_default_account_for_category(c, entity_type or "enskild_firma") == account:  # type: ignore[arg-type]
      return c
  return "income_other" if account.startswith("3") else "expense_other"


def agent_booking_for(p: Mapping[str, Any], entity_type: str | None = None) -> dict[str, Any] | None:
  """The proposal as categorize_transaction's arguments (category + account_override + vat_treatment); None for a
  counterpart pattern with several business lines, which only the app's own booking can post as stored."""
  booking = p["booking"]
  if booking["kind"] == "account":
    return {"category": booking["category"], "account_override": booking["account"], "vat_treatment": booking["vat_treatment"]}
  if booking["kind"] == "template":
    t = get_template_by_id(booking["template_id"])
    if not t:
      return None
    accounts = resolve_template_accounts_for_entity(t, entity_type)
    resolved = {
      "debit_account": accounts["debitAccount"] if accounts["debitAccount"] is not None else t["debit_account"],
      "credit_account": accounts["creditAccount"] if accounts["creditAccount"] is not None else t["credit_account"],
    }
    return {"category": booking["category"], "account_override": business_account(resolved), "vat_treatment": _nn(t["vat_treatment"], "exempt")}
  business_lines = [line for line in (p.get("line_pattern") or []) if line.get("type") == "business"]
  if len(business_lines) > 1:
    return None
  account = business_lines[0]["account"] if business_lines and business_lines[0].get("account") is not None else business_account(p)
  return {"category": category_for_account(account, entity_type), "account_override": account, "vat_treatment": _nn(p.get("vat_treatment"), "exempt")}


def why_text_sv(p: Mapping[str, Any]) -> str:
  """The why in Swedish, for surfaces without the UI's message catalog (the MCP tool)."""
  source = p.get("source")
  if source == "rule":
    return "Enligt företagets regel"
  if source == "counterparty":
    count = p["seen_count"] if p.get("seen_count") is not None else 1
    return f"Bokförd så {count} {'gång' if count == 1 else 'gånger'} tidigare"
  if source == "catalog":
    return "Känt mönster i bankens text"
  if source == "recent":
    return "Nyligen använd mall (matchade inte raden)"
  if source == "assistant":
    return "Assistentens läsning av underlaget" if p.get("has_underlag") else "Assistentens läsning av raden"
  return "Vald av användaren"
