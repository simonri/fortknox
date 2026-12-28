"""Port of src/lib/collections/eligibility.ts (early, for invoicing.delta.02 and invoicing.api.16): whether an invoice may be
handed over to the collections provider, and what the handover dialog has to show: the claim, the checklist, the attestations a
person must give, and the debtor's data. Pure: collections_readiness loads the facts; this decides. Shown as a checklist, never as
a silently disabled button.

Overdue is computed from the due date (Europe/Stockholm), never from status 'overdue', which only provider importers write. The
claim is the customer's share as printed ("Att betala": öresavrundning, then the ROT/RUT deduction); Skatteverket's share is
never the customer's.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict

from api.bookkeeping.credit_note_state import is_credit_note_document
from api.common.dates import days_past_due
from api.common.invariants.org_number import normalize_org_number
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.invoices.collections_personal_number import ADULT_AGE
from api.invoices.matchable_statuses import is_owed_invoice_status
from api.invoices.rounding import get_amount_to_pay
from api.money import from_double, round_ore_double, to_double
from api.vat.country_codes import normalize_country_code


@dataclass(frozen=True, slots=True)
class CollectionClaim:
  # What the customer was asked to pay, as printed.
  amount: Decimal
  # The VAT inside `amount`, pro rata.
  vat_amount: Decimal
  # The customer's share still unpaid, never above `amount`.
  remaining: Decimal


def collection_claim(invoice: Mapping[str, Any], company_ore_rounding: bool | None) -> CollectionClaim:
  """collectionClaim: the printed amount due, its VAT pro rata, and what is still unpaid of it. `remaining` is the
  printed amount less what the customer has paid, so it never disagrees with the amount by the öresavrundning."""
  company = {"ore_rounding": True if company_ore_rounding is None else company_ore_rounding}
  amount = round_ore_double(to_double(get_amount_to_pay(invoice, company).to_pay))
  total = to_double(invoice["total"])
  vat_amount = round_ore_double(to_double(invoice["vat_amount"]) * amount / total) if total > 0 else 0.0
  remaining = round_ore_double(max(0.0, min(amount, amount - to_double(invoice.get("paid_amount") or 0))))
  return CollectionClaim(amount=from_double(amount), vat_amount=from_double(max(0.0, min(vat_amount, amount))), remaining=from_double(remaining))


class EligibilityFacts(TypedDict):
  # The invoice's columns, amounts in the invoice currency.
  invoice: Mapping[str, Any]
  # The customer's columns with `personalNumber` (DebtorPersonalNumber); None without one.
  customer: Mapping[str, Any] | None
  # Today in Europe/Stockholm (YYYY-MM-DD).
  today: str
  # company_settings.ore_rounding (None = the default, on).
  companyOreRounding: bool | None
  # minimum_amount and reminder_fee_terms_since.
  connection: Mapping[str, Any]
  # The provider's features from the catalogue; None when it cannot be read (v1 rules apply).
  features: Mapping[str, Any] | None
  # The invoice's open case, if any: {id, stage}.
  openCase: Mapping[str, Any] | None
  # The invoice's latest registered case was closed by the provider as paid. Until the collected payment is booked the invoice
  # still reads as owed in the books, but the provider has the money: a new handover would claim it twice.
  latestCaseClosedPaid: NotRequired[bool]
  # Credit notes against the invoice that are not cancelled: [{status}].
  creditNotes: Sequence[Mapping[str, Any]]
  # delivered: an email that left and did not bounce, a recorded manual send, or a Peppol delivery the network took;
  # not_delivered: sends were attempted but none is known to have arrived; no_history: no delivery history at all.
  delivery: Literal["delivered", "not_delivered", "no_history"]
  # The invoice came from another system (a provider migration).
  imported: bool
  # The customer answered one of our reminders.
  reminderResponse: Literal["disputed", "marked_paid"] | None


class Eligibility(TypedDict):
  # amount as printed, vatAmount inside it pro rata, remaining still unpaid (never above amount).
  claim: dict[str, Decimal]
  # Whole days past the due date (0 when not yet overdue).
  overdueDays: int | float
  debtorKind: Literal["business", "private"]
  # The checks that stop the handover: {code, params?}. The code is the i18n key.
  blocks: list[dict[str, Any]]
  # Things the dialog shows without stopping the handover.
  hints: list[str]
  # None when the invoice is known to have reached the customer.
  deliveryAttestation: Literal["not_delivered", "imported"] | None
  # The customer's answer to one of our reminders, which a person must have handled.
  responseAttestation: Literal["disputed", "marked_paid"] | None
  # A reminder fee agreed for THIS invoice: issued here on or after the date the company's terms state one.
  reminderFeeAgreed: bool
  reminderFeeSince: str | None
  # No blocking check failed (attestations are separate).
  eligible: bool


TIME_BAR_YEARS = {"private": 3, "business": 10}
"""Preskriptionslag (1981:130) 2 §: three years for a consumer claim, ten otherwise."""

# v1 when the catalogue cannot be read: SEK and Swedish customers only.
_DEFAULT_FEATURES: Mapping[str, Any] = {"currencies": ["SEK"], "debtorCountries": ["SE"], "privateDebtors": True, "minimumAmount": 0}

_WHITESPACE = js_re(r"\s")


def _years_before(day: str, years: int) -> str:
  y, m, d = (int(part) for part in day.split("-"))
  # The same calendar day; 29 February rolls to 1 March, as Date.UTC does.
  leap = (y - years) % 4 == 0 and ((y - years) % 100 != 0 or (y - years) % 400 == 0)
  return f"{y - years:04d}-03-01" if (m, d) == (2, 29) and not leap else f"{y - years:04d}-{m:02d}-{d:02d}"


def debtor_kind_of(customer_type: str | None) -> Literal["business", "private"]:
  """The debtor's kind as the contract knows it."""
  return "private" if customer_type == "individual" else "business"


def debtor_country_code(country: str | None) -> str:
  """The customer's country as the ISO 3166-1 alpha-2 code the provider's debtor countries and the debtor address use: a name
  ("Sverige", "Sweden", any case), a code with spaces around it and the alpha-3 "SWE" all read as SE. A value nothing maps stays
  as written in upper case, so it still reads as foreign. Empty for no country."""
  raw = js_trim(country or "")
  if not raw:
    return ""
  mapped = normalize_country_code(raw)
  return mapped if mapped is not None else "SE" if raw.upper() == "SWE" else raw.upper()


def missing_address_fields(customer: Mapping[str, Any]) -> list[str]:
  """The postal address fields a handover needs that the customer lacks (i18n keys)."""
  missing = [field for field in ("address_line1", "postal_code", "city", "country") if not js_trim(customer[field] or "")]
  if "postal_code" not in missing and len(_WHITESPACE.sub("", customer["postal_code"])) < 3:
    missing.insert(1 if "address_line1" in missing else 0, "postal_code")
  return missing


def evaluate_eligibility(facts: EligibilityFacts) -> Eligibility:
  invoice, customer, today = facts["invoice"], facts["customer"], facts["today"]
  features = facts["features"] if facts["features"] is not None else _DEFAULT_FEATURES
  blocks: list[dict[str, Any]] = []
  hints: list[str] = []

  def block(code: str, params: dict[str, Any] | None = None) -> None:
    blocks.append({"code": code, "params": params} if params else {"code": code})

  # 1. A customer invoice of our own, not a credit note, quote, proforma or delivery note.
  if is_credit_note_document(invoice):
    block("elig_credit_note")
  elif (invoice["document_type"] if invoice["document_type"] is not None else "invoice") != "invoice" or invoice["is_self_billed"]:
    block("elig_not_invoice")
  if any(c["status"] == "draft" for c in facts["creditNotes"]):
    block("elig_credit_draft")
  elif facts["creditNotes"]:
    block("elig_credited")

  # 2. Issued and still owed.
  claim = collection_claim(invoice, facts["companyOreRounding"])
  if not is_owed_invoice_status(invoice["status"]):
    block("elig_paid" if invoice["status"] == "paid" else "elig_not_sent")
  elif claim.remaining <= 0 or invoice["remaining_amount"] <= 0:
    block("elig_paid")

  # 3. Overdue from the due date, never from status.
  overdue_days = days_past_due(invoice["due_date"], today)
  if overdue_days == 0:
    block("elig_not_overdue")

  # 4. Currency and the customer's country, per the provider's features.
  customer_type = customer["customer_type"] if customer else None
  debtor_kind = debtor_kind_of(customer_type)
  if invoice["currency"] not in features["currencies"]:
    block("elig_currency")
  country = debtor_country_code(customer["country"] if customer else None)
  if customer and (customer_type in ("eu_business", "non_eu_business") or (country and country not in features["debtorCountries"])):
    block("elig_foreign")
  if customer and debtor_kind == "private" and not features["privateDebtors"]:
    block("elig_private_unsupported")

  # 5. At least the company's minimum (and the provider's).
  minimum = max(facts["connection"]["minimum_amount"], features["minimumAmount"] if features["minimumAmount"] is not None else 0)
  if 0 < claim.remaining < minimum:
    block("elig_below_minimum", {"amount": minimum})

  # 6. Not already with the provider, not already collected by it, and the customer not marked "Skicka aldrig till inkasso".
  if facts["openCase"]:
    block("elig_open_case")
  elif facts.get("latestCaseClosedPaid") and not any(b["code"] == "elig_paid" for b in blocks):
    block("elig_collected_unbooked")
  if customer and customer.get("collections_excluded") is True:
    block("debtor_excluded")

  # 7. The debtor's data.
  if customer:
    missing = missing_address_fields(customer)
    if missing:
      block("debtor_missing_address", {"fields": ",".join(missing)})
    if debtor_kind == "business" and country == "SE":
      if not js_trim(customer["org_number"] or ""):
        block("debtor_missing_org_number")
      elif not normalize_org_number(customer["org_number"]):
        block("debtor_invalid_org_number")
    if debtor_kind == "private":
      personal_number = customer["personalNumber"]
      if personal_number["status"] == "none":
        hints.append("debtor_missing_personal_number")
      elif personal_number["status"] == "invalid":
        hints.append("debtor_invalid_personal_number")
      elif personal_number["age"] < ADULT_AGE:
        block("elig_minor")
  else:
    block("debtor_missing_customer")

  # 10. Possibly time-barred: refused in this version (no avbrott attestation).
  if invoice["due_date"] < _years_before(today, TIME_BAR_YEARS[debtor_kind]):
    block("elig_time_barred")

  # 11. No ROT/RUT share refused by Skatteverket.
  if (invoice["deduction_reclaimed_total"] or 0) > 0:
    block("elig_rot_rut_reclaimed")

  # 8 and 9: attestations, not blocks.
  delivery_attestation: Literal["not_delivered", "imported"] | None = None
  if facts["imported"] or facts["delivery"] == "no_history":
    delivery_attestation = "imported"
  elif facts["delivery"] == "not_delivered":
    delivery_attestation = "not_delivered"

  # Lag (1981:739) 2 §: a reminder fee only if agreed no later than when the debt arose. Per invoice: issued here on or after the
  # date the company's terms state one; an imported invoice never carries one.
  since = facts["connection"]["reminder_fee_terms_since"]
  return {
    "claim": {"amount": claim.amount, "vatAmount": claim.vat_amount, "remaining": claim.remaining},
    "overdueDays": overdue_days,
    "debtorKind": debtor_kind,
    "blocks": blocks,
    "hints": hints,
    "deliveryAttestation": delivery_attestation,
    "responseAttestation": facts["reminderResponse"],
    "reminderFeeAgreed": bool(since) and invoice["invoice_date"] >= since and delivery_attestation != "imported",
    "reminderFeeSince": since,
    "eligible": not blocks,
  }
