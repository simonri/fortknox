"""One booking proposal, whoever made it (port of lib/bookkeeping/proposal.ts).

Every source that can say how a transaction books (a rule that matched, a learned counterpart, the catalog's keywords,
the assistant's read, or the person picking) produces a BookingProposal, and every surface consumes it: the row chip,
the review dialog, the row's direct booking, the assistant's candidate slate and the MCP suggestion tool. `booking`
is the one field that decides how it posts, exactly one of the shapes the categorize API accepts:

  {kind: 'template', template_id, category}             a catalog template (the server books its lines)
  {kind: 'counterparty', counterparty_template_id}      a learned counterpart rule
  {kind: 'account', account, vat_treatment, category,   one business account with an explicit VAT treatment;
   reverse_charge_kind?}                                reverse_charge_kind names the basis box of a reverse-charge
                                                        purchase (ruta 20/21/22), an EU service without it

Source 'precedent' is how the company last booked a bank row of the same counterparty, read from the posted verifikat
where no counterparty rule proposes: one account against the bank, with seen_count the earlier bookings that agree. It is
no rule, and never books without a review.

Proposals are plain dicts with the TS's keys (they reach the client and the MCP tool as JSON); a key the TS left
undefined is left out. Pure data and pure functions over the static catalog.

What the evidence keys mean (the why line and the direct-booking policy read them):
  seen_count, rule_mode, rule_own, rule_requires_review, has_underlag
  template_version               the version of the counterpart rule that proposed it (categorization_templates.version)
  rule_always_review             a learned counterpart rule a person set to always ask
  rule_import_unconfirmed        a counterpart rule from an imported history no booking here has confirmed: asks once
  review_blocked                 a booking review rule of the company matches: never booked without a person's review
  contested                      a weak counterpart match the assistant's stored read booked on another account: never the
                                 row's recommendation, never booked without a review
  direction_mismatch             a counterpart matched on money moving against its learned direction, likely a refund or
                                 credit: the legs are mirrored as the booking mirrors them, never without a review
                                 (crm#1598)
  read_reverse_charge_kind       the box the assistant's fresh read reports this purchase in, set only when it is not one
                                 the proposal books (accounted#37), or the proposal books Swedish moms (crm#1498): never
                                 booked without a review
  reverse_charge_box_unconfirmed a counterpart pair booking reverse charge in the default box, which neither its cost
                                 account nor the company's posted bookings confirm: never booked without a review
  vat_unknown                    a counterpart whose bookings carried moms that is no one Swedish rate of the net: the
                                 underlag's moms is stated in a review, never offered as momsfri
  clearing                       source 'clearing': the record behind it (ClearingEvidence), never without a review
  replaces_learned_rule          the assistant's proposal where an auto-learned mapping row stood: never without a review
"""

import re
from collections.abc import Mapping
from typing import Any, Literal, NotRequired, TypedDict

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.bookkeeping.bank_leg import is_cash_ledger
from api.bookkeeping.booking_templates import get_template_by_id
from api.bookkeeping.category_mapping import get_default_account_for_category, get_default_vat_treatment_for_category
from api.bookkeeping.proposal_lines import resolve_template_accounts_for_entity
from api.bookkeeping.template_group_colors import TemplateHue, account_hue, template_group_hue
from api.bookkeeping.template_groups import group_for_account
from api.bookkeeping.template_library import is_library_template_id
from api.bookkeeping.vat_entries import (
  DEFAULT_REVERSE_CHARGE_KIND,
  REVERSE_CHARGE_TREATMENT_KINDS,
  ReverseChargeKind,
  reverse_charge_kind_for_basis_account,
  reverse_charge_kind_for_supplier_type,
  reverse_charge_kind_ruta,
)

type ProposalSource = Literal["rule", "recent", "catalog", "counterparty", "assistant", "manual", "clearing", "precedent"]


class ClearingEvidence(TypedDict):
  """What a clearing proposal (source 'clearing') rests on: another block's own record that this money was already booked
  onto a clearing account, so the bank row clears that account instead of being booked as revenue again. Today the till:
  card and Swish on the day voucher.

  fit: 'receipt' is one Swish receipt, to the öre; 'days' the card tender of one to three business days; 'balance' the
  open card balance up to a day. business_dates ascend; receipt_number is for fit 'receipt'; expected_amount is what the
  record says arrives."""

  channel: Literal["pos"]
  kind: Literal["swish", "card"]
  fit: Literal["receipt", "days", "balance"]
  account: str
  business_dates: list[str]
  receipt_number: NotRequired[str]
  expected_amount: Any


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
  reverse_charge_kind?, amount, confidence?, description?, has_underlag?
  """
  vat = _nn(_nn(input_.get("vat_treatment"), get_default_vat_treatment_for_category(input_["category"])), "exempt")
  amount = input_["amount"]
  proposal: dict[str, Any] = {
    "template_id": input_["id"],
    "source": input_["source"],
    "booking": {
      "kind": "account",
      "account": input_["account"],
      "vat_treatment": vat,
      "category": input_["category"],
      **_kind_for(vat, input_.get("reverse_charge_kind")),
    },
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


def _kind_for(vat: str, kind: str | None) -> dict[str, str]:
  """The basis box travels only with the treatment it belongs to."""
  return {"reverse_charge_kind": kind} if vat == "reverse_charge" and kind else {}


PROPOSAL_REVERSE_CHARGE_KINDS: tuple[ReverseChargeKind, ...] = tuple(REVERSE_CHARGE_TREATMENT_KINDS.values())
"""The basis boxes a bank booking can name (the categorize body's reverse_charge_kind), in momsdeklaration order: goods
from another EU country (ruta 20, 4515), services from another EU country (ruta 21, 4535), services from outside the EU
(ruta 22, 4531)."""


def reverse_charge_kind_of(p: Mapping[str, Any]) -> ReverseChargeKind | None:
  """The basis box a proposal's reverse charge names: an account booking's reverse_charge_kind, or what a catalog
  template's supplier type books (it_saas_non_eu is ruta 22). None when it is no reverse charge or names none (the server
  then books an EU service), and for a box a bank booking cannot name."""
  booking = p["booking"]
  if booking["kind"] == "account":
    return booking.get("reverse_charge_kind") if booking["vat_treatment"] == "reverse_charge" else None
  template = template_behind(p)
  if not template or template["vat_treatment"] != "reverse_charge" or not template.get("reverse_charge_supplier_type"):
    return None
  kind = reverse_charge_kind_for_supplier_type(template["reverse_charge_supplier_type"])
  return kind if kind in PROPOSAL_REVERSE_CHARGE_KINDS else None


# The offset leg of a learned basis pair: 4598, or a company's own 4599 (patternReplayPlan).
_RC_BASIS_OFFSET = re.compile(r"4[45]9[0-9]")


def _booked_vat_treatment(p: Mapping[str, Any]) -> Any:
  """The treatment a proposal without a learned pattern books: the account booking's, else the catalog template's, else
  the proposal's own."""
  if p["booking"]["kind"] == "account":
    return p["booking"]["vat_treatment"]
  template = template_behind(p)
  return _nn(template["vat_treatment"] if template else None, p.get("vat_treatment"))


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


type DisputedVat = ReverseChargeKind | Literal["swedish_vat"]
"""What a proposal books on a purchase, as a reverse-charge dispute names it: one of the reverse-charge boxes, or
'swedish_vat' for ingående moms at a Swedish rate (2641, ruta 48)."""


class ReverseChargeBoxDispute(TypedDict):
  proposal: DisputedVat
  read: ReverseChargeKind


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


def reverse_charge_box_dispute(p: Mapping[str, Any]) -> ReverseChargeBoxDispute | None:
  """The box a proposal books and the one the assistant's read names, when the two differ (read_reverse_charge_kind,
  accounted#37); None otherwise. A proposal that books Swedish moms where the read names a reverse-charge box disputes as
  'swedish_vat' (crm#1498)."""
  read = p.get("read_reverse_charge_kind")
  if not read:
    return None
  boxes = reverse_charge_boxes_of(p)
  if not boxes:
    return {"proposal": "swedish_vat", "read": read} if books_swedish_input_vat(p) else None
  own = next((k for k in boxes if k != read), None)
  return {"proposal": own, "read": read} if own else None


def in_reverse_charge_box(p: Mapping[str, Any], kind: ReverseChargeKind, amount: Any, entity_type: str | None = None) -> dict[str, Any] | None:
  """The proposal with its reverse charge in another box, as the review offers it when the read disagrees on the box
  (accounted#37): one account against the bank on the proposal's own cost account. What says where it came from (source,
  why, the counterpart's count) stays, so the review still names it. None when the booking has several cost lines, which
  one account cannot carry."""
  cost = _single_cost_line(p, entity_type)
  if not cost:
    return None
  account = cost["account"]
  booking = p["booking"]
  category = _category_fallback(amount) if booking["kind"] == "counterparty" else carried_category(booking["category"], account, amount)
  dims = _nn(p.get("default_dimensions"), cost.get("dimensions"))
  return {
    **{k: v for k, v in p.items() if k != "read_reverse_charge_kind"},
    "booking": {"kind": "account", "account": account, "vat_treatment": "reverse_charge", "category": category, "reverse_charge_kind": kind},
    "debit_account": account if amount < 0 else "1930",
    "credit_account": "1930" if amount < 0 else account,
    "line_pattern": None,
    "vat_treatment": "reverse_charge",
    "default_dimensions": dims if dims else None,
  }


def _single_cost_line(p: Mapping[str, Any], entity_type: str | None = None) -> dict[str, Any] | None:
  """The one account a proposal books its cost on ({account, dimensions?}), beside any basis pair; None for several."""
  booking = p["booking"]
  if booking["kind"] == "account":
    return {"account": booking["account"]}
  if booking["kind"] == "template":
    t = template_behind(p)
    return {"account": _template_business_account(t, entity_type)} if t else None
  if not p.get("line_pattern"):
    return {"account": business_account(p)}
  costs = [
    line
    for line in p["line_pattern"]
    if line.get("type") == "business" and not reverse_charge_kind_for_basis_account(line["account"]) and not _RC_BASIS_OFFSET.fullmatch(line["account"])
  ]
  return {"account": costs[0]["account"], "dimensions": costs[0].get("dimensions")} if len(costs) == 1 else None


def _template_business_account(t: Mapping[str, Any], entity_type: str | None, skattekonto_account: str | None = None) -> str:
  """The business account a catalog template books for this company (entity form and skattekonto resolved)."""
  accounts = resolve_template_accounts_for_entity(t, entity_type, skattekonto_account)
  return business_account(
    {"debit_account": _nn(accounts["debitAccount"], t["debit_account"]), "credit_account": _nn(accounts["creditAccount"], t["credit_account"])}
  )


def reverse_charge_box_number(kind: ReverseChargeKind) -> str:
  """The box's number as the momsdeklaration prints it: '21' for ruta 21."""
  return reverse_charge_kind_ruta(kind).replace("ruta", "", 1)


def _category_fallback(amount: Any) -> str:
  return "expense_other" if amount < 0 else "income_other"


def carried_category(category: str, account: str, amount: Any) -> str:
  """The category a booking keeps when someone names another account for it: the person in the review, or the assistant's
  pick taken over the proposal shown. An expense or income category carries over, it only says which way the row books.
  'private' (and 'uncategorized') does not, unless the new account is a balance-sheet one: the category path books those
  without a moms line whatever VAT treatment rides along, so a cost account set by hand over the assistant's "private"
  pick was booked without the moms its underlag states (PostHog 170)."""
  if category.startswith(("expense_", "income_")) or account.startswith("2"):
    return category
  return _category_fallback(amount)


def with_account(p: Mapping[str, Any], account: str, vat_treatment: str, amount: Any, label: str | None = None, last_kind: str | None = None) -> dict[str, Any]:
  """The booking after the person set its account or VAT in the review: one account against the bank, and theirs from here
  on (source 'manual'). What the proposal it replaces said about itself (its why, its confidence, the rule or read behind
  it) is left behind (PostHog 170). `label` names the account the person picked; a VAT change alone keeps the name.

  A reverse charge keeps its basis box: the one the booking has across an account change, otherwise `last_kind`, the box
  the review last held, so a person who leaves reverse charge and picks it again gets the box back (accounted#35)."""
  return _persons_booking(p, account, vat_treatment, amount, label, _nn(reverse_charge_kind_of(p), last_kind))


def with_reverse_charge_kind(p: Mapping[str, Any], kind: ReverseChargeKind, amount: Any) -> dict[str, Any]:
  """The person's pick of the box a reverse-charge purchase reports its basis in (ruta 20, 21 or 22), on the account the
  booking has: the review's correction of a box the proposal got wrong (accounted#35)."""
  account = p["booking"]["account"] if p["booking"]["kind"] == "account" else business_account(p)
  return _persons_booking(p, account, "reverse_charge", amount, None, kind)


def _persons_booking(p: Mapping[str, Any], account: str, vat_treatment: str, amount: Any, label: str | None, kind: str | None) -> dict[str, Any]:
  booking = p["booking"]
  category = _category_fallback(amount) if booking["kind"] == "counterparty" else carried_category(booking["category"], account, amount)
  proposal: dict[str, Any] = {
    "template_id": f"account:{account}",
    "source": "manual",
    "booking": {"kind": "account", "account": account, "vat_treatment": vat_treatment, "category": category, **_kind_for(vat_treatment, kind)},
    "name_sv": _nn(label, p["name_sv"]),
    "name_en": _nn(label, p["name_en"]),
    "group": "account",
    "debit_account": account if amount < 0 else "1930",
    "credit_account": "1930" if amount < 0 else account,
    "confidence": 1,
    "description_sv": "",
    "risk_level": "LOW",
    "requires_review": False,
    "vat_treatment": vat_treatment,
  }
  if "default_dimensions" in p:
    proposal["default_dimensions"] = p["default_dimensions"]
  return proposal


def categorize_body_for(p: Mapping[str, Any], extras: Mapping[str, Any] | None = None) -> dict[str, Any]:
  """The body POST /transactions/{id}/categorize books this proposal with. extras: dimensions, vatAmount, inboxItemId.
  A counterpart sends no vat_amount (the server would ignore it). proposal_id says which suggestion the booking started
  from, for suggestion_log; a proposal the person built themselves names none."""
  extras = extras or {}
  dims = {"dimensions": extras["dimensions"]} if extras.get("dimensions") else {}
  vat_amount = {"vat_amount": extras["vatAmount"]} if extras.get("vatAmount") is not None else {}
  inbox = {"inbox_item_id": extras["inboxItemId"]} if extras.get("inboxItemId") else {}
  source = {} if p["source"] == "manual" else {"proposal_id": p["template_id"]}
  booking = p["booking"]
  if booking["kind"] == "template":
    return {"is_business": True, "category": booking["category"], "template_id": booking["template_id"], **dims, **vat_amount, **inbox, **source}
  if booking["kind"] == "counterparty":
    return {"is_business": True, "counterparty_template_id": booking["counterparty_template_id"], **dims, **inbox, **source}
  return {
    "is_business": True,
    "category": booking["category"],
    "account_override": booking["account"],
    "vat_treatment": booking["vat_treatment"],
    **_kind_for(booking["vat_treatment"], booking.get("reverse_charge_kind")),
    **dims,
    **vat_amount,
    **inbox,
    **source,
  }


def template_behind(p: Mapping[str, Any]) -> Any:
  """The catalog template behind a proposal, when it has one."""
  return get_template_by_id(p["booking"]["template_id"]) if p["booking"]["kind"] == "template" else None


def why_key_for(p: Mapping[str, Any]) -> dict[str, Any]:
  """The i18n key (tx_quick_review) and values for the one-line why."""
  source = p.get("source")
  if source == "clearing":
    return _clearing_why_key(p)
  if source == "rule":
    return {"key": "rec_why_rule"}
  if source == "counterparty":
    key = "rec_why_counterparty_refund" if p.get("direction_mismatch") else "rec_why_counterparty"
    return {"key": key, "values": {"count": _nn(p.get("seen_count"), 1)}}
  if source == "catalog":
    return {"key": "rec_why_catalog"}
  if source == "recent":
    return {"key": "rec_why_recent"}
  if source == "precedent":
    return {"key": "rec_why_precedent", "values": {"count": _nn(p.get("seen_count"), 1)}}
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
  # Every representation account (avdragsgill or not) is the representation category, not only the category's default:
  # with the default 6072 a 6071 booking read as expense_other, which also let it past the grant refusal of
  # representation (accounted#86).
  if group_for_account(account) == "representation":
    return "expense_representation"
  for c in _ACCOUNT_CATEGORIES:
    # The mapping needs a definite entity type; without one the sole trader default.
    if get_default_account_for_category(c, entity_type or "enskild_firma") == account:  # type: ignore[arg-type]
      return c
  return "income_other" if account.startswith("3") else "expense_other"


def agent_booking_for(p: Mapping[str, Any], entity_type: str | None = None, skattekonto_account: str | None = None) -> dict[str, Any] | None:
  """The proposal as categorize_transaction's arguments (category + account_override + vat_treatment); None for a
  counterpart pattern with several business lines, which only the app's own booking can post as stored, and for a
  counterpart whose moms is unknown (vat_unknown): no vat_treatment states it, and 'exempt' would drop the moms the
  underlag states. The agent reads the underlag and books its moms itself (vat_amount)."""
  if p.get("vat_unknown"):
    return None
  booking = p["booking"]
  if booking["kind"] == "account":
    return {"category": booking["category"], "account_override": booking["account"], "vat_treatment": booking["vat_treatment"]}
  if booking["kind"] == "template":
    t = get_template_by_id(booking["template_id"])
    if not t:
      return None
    account = _template_business_account(t, entity_type, skattekonto_account)
    return {"category": booking["category"], "account_override": account, "vat_treatment": _nn(t["vat_treatment"], "exempt")}
  business_lines = [line for line in (p.get("line_pattern") or []) if line.get("type") == "business"]
  if len(business_lines) > 1:
    return None
  account = business_lines[0]["account"] if business_lines and business_lines[0].get("account") is not None else business_account(p)
  return {"category": category_for_account(account, entity_type), "account_override": account, "vat_treatment": _nn(p.get("vat_treatment"), "exempt")}


class CategorizeArgs(TypedDict):
  category: str
  account_override: str
  vat_treatment: str
  proposal_id: str


def _tool_vat_treatment(p: Mapping[str, Any], vat: str) -> str:
  """categorize_transaction's spelling of a reverse-charge basis box ('reverse_charge_non_eu_services'): the box the
  proposal names, an account booking's or a catalog template's supplier type, which otherwise reached the agent as plain
  reverse_charge and booked ruta 21."""
  kind = reverse_charge_kind_of(p) if vat == "reverse_charge" else None
  return next((spelled for spelled, k in REVERSE_CHARGE_TREATMENT_KINDS.items() if k == kind), vat)


def categorize_args_for(p: Mapping[str, Any], entity_type: str | None = None, skattekonto_account: str | None = None) -> CategorizeArgs | None:
  """agent_booking_for plus the proposal's stable id: the arguments the MCP suggestion tool hands an agent, so a booking
  made from them says which suggestion it started from (recorded in suggestion_log, never booked). A reverse charge that
  names its basis box is spelled the way categorize_transaction takes it, so it lands in the box the proposal shows."""
  booking = agent_booking_for(p, entity_type, skattekonto_account)
  if not booking:
    return None
  return {
    "category": booking["category"],
    "account_override": booking["account_override"],
    "vat_treatment": _tool_vat_treatment(p, booking["vat_treatment"]),
    "proposal_id": p["template_id"],
  }


def _clearing_why_key(p: Mapping[str, Any]) -> dict[str, Any]:
  e = p.get("clearing")
  if not e:
    return {"key": "rec_why_manual"}
  dates = e["business_dates"]
  first, last = (dates[0], dates[-1]) if dates else ("", "")
  if e["fit"] == "receipt":
    return {"key": "rec_why_clearing_receipt", "values": {"receipt": _nn(e.get("receipt_number"), ""), "date": last, "account": e["account"]}}
  if e["fit"] == "days":
    return {"key": "rec_why_clearing_days", "values": {"count": len(dates), "first": first, "last": last, "account": e["account"]}}
  return {"key": "rec_why_clearing_balance", "values": {"date": last, "account": e["account"]}}


def clearing_reason_sv(e: Mapping[str, Any]) -> str:
  """A clearing proposal's reason in Swedish: what the record says and why the row books against the clearing account. The
  proposal's description, the MCP tool's why and the assistant's candidate reason."""
  dates = e["business_dates"]
  first, last = (dates[0], dates[-1]) if dates else ("", "")
  if e["fit"] == "receipt":
    what = f"Swish-betalning som stämmer på öret med kvitto {_nn(e.get('receipt_number'), '')} i kassan {last}"
  elif e["fit"] == "days":
    what = f"Kortutbetalning som motsvarar kortförsäljningen i kassan {f'{first} till {last}' if len(dates) > 1 else first}"
  else:
    what = f"Kortutbetalning som motsvarar kortpengarna från kassan som inte kommit in på banken, till och med {last}"
  return (
    f"{what}. Försäljningen bokförs i dagskassan, så raden bokförs mot {e['account']} och inte som intäkt igen, " + "annars räknas försäljningen två gånger."
  )


def why_text_sv(p: Mapping[str, Any]) -> str:
  """The why in Swedish, for surfaces without the UI's message catalog (the MCP tool)."""
  why = _source_why_sv(p)
  if p.get("vat_unknown"):
    # Unknown moms is said first; a box the read disputes is said after it.
    why += (
      ", men momsen på motpartens bokningar är inte 25, 12 eller 6 % av beloppet och går inte att föreslå: "
      + "bokför momsen som underlaget anger (vat_amount), inte som momsfri"
    )
  box = reverse_charge_box_dispute(p)
  if not box:
    if not p.get("reverse_charge_box_unconfirmed"):
      return why
    return (
      f"{why}, men motpartens ruta för omvänd skattskyldighet är inte inlärd: förslaget bokför ruta 21 (tjänst från en säljare "
      + "i ett annat EU-land), ruta 22 gäller en säljare utanför EU. Se fakturan"
    )
  read = reverse_charge_box_number(box["read"])
  if box["proposal"] == "swedish_vat":
    return (
      f"{why}, men assistentens läsning säger att säljaren finns utomlands: omvänd skattskyldighet i ruta {read}, inte svensk moms. "
      + "Svensk moms gäller bara om fakturan visar svensk moms och säljarens svenska momsregistreringsnummer"
    )
  return (
    f"{why}, men assistentens läsning lägger köpet i ruta {read}, inte ruta {reverse_charge_box_number(box['proposal'])}: "
    + "rätt ruta beror på vilket bolag som fakturerar, se fakturan"
  )


def _source_why_sv(p: Mapping[str, Any]) -> str:
  source = p.get("source")
  count = _nn(p.get("seen_count"), 1)
  times = f"{count} {'gång' if count == 1 else 'gånger'}"
  if source == "clearing":
    return clearing_reason_sv(p["clearing"]) if p.get("clearing") else "Pengar som redan är bokförda på ett avräkningskonto"
  if source == "rule":
    return "Enligt företagets regel"
  if source == "counterparty":
    if p.get("direction_mismatch"):
      return (
        f"Motparten är bokförd {times} tidigare, men pengarna går åt andra hållet: troligen en återbetalning eller kreditering, "
        + "som bokförs omvänt mot samma konto. Stäm av mot kreditnotan eller ursprungsköpet"
      )
    seen = f"Bokförd så {times} tidigare"
    return f"{seen}, men matchningen är svag och assistentens läsning av raden bokför annorlunda" if p.get("contested") else seen
  if source == "catalog":
    return "Känt mönster i bankens text"
  if source == "recent":
    return "Nyligen använd mall (matchade inte raden)"
  if source == "precedent":
    return f"Som förra gången: motparten är bokförd så {times} tidigare. Ingen regel finns för motparten, så bokningen granskas"
  if source == "assistant":
    return "Assistentens läsning av underlaget" if p.get("has_underlag") else "Assistentens läsning av raden"
  return "Vald av användaren"
