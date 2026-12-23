"""Maps a TransactionCategory to BAS accounts for journal entry creation (port of lib/bookkeeping/category-mapping.ts).

getCategoryAccountMapping with its EXPENSE_ACCOUNTS / INCOME_ACCOUNTS tables was ported early by bookkeeping.api.03;
bookkeeping.api.04 adds buildMappingResultFromCategory and the category defaults. The VAT figures compute in the TS's
doubles (round_ore_double for roundOre) and leave as Decimal (from_double), like the booking templates.

Account mapping follows the Swedish BAS kontoplan (1xxx assets, 2xxx equity and liabilities, 3xxx revenue, 4xxx cost
of goods sold, 5xxx-6xxx external expenses, 7xxx personnel, 8xxx financial items). Private/owner transaction
accounts live in api.companies.entity_type (owner_settlement_account): EF 2013/2018, AB 2893, ideell förening 2890.
"""

import math
from collections.abc import Mapping
from typing import Any, TypedDict

from api.accounts import service as currency
from api.bookkeeping.gross_split import max_vat_in_gross, vat_within_gross_ceiling
from api.bookkeeping.vat_entries import BankRowNature, ReverseChargeKind, bank_row_vat_lines, get_vat_rate
from api.bookkeeping.vat_registration import is_not_vat_registered, vat_treatment_for_registration
from api.common.js_error import is_number, js_str
from api.common.js_json import js_number
from api.common.shared_types import EntityType, MappingResult
from api.companies.entity_type import owner_settlement_account, template_account_for_form
from api.money import from_double, round_ore_double, to_double


class CategoryAccountMapping(TypedDict):
  debitAccount: str
  creditAccount: str
  vatTreatment: str | None


# Default bank account - typically 1930 (Företagskonto/checkkonto)
BANK_ACCOUNT = "1930"

# Single source of truth for category -> expense account mapping
EXPENSE_ACCOUNTS: dict[str, str] = {
  "expense_equipment": "5410",  # Förbrukningsinventarier
  "expense_software": "5420",  # Programvaror
  "expense_travel": "5890",  # Övriga resekostnader (5800 är gruppkonto)
  "expense_office": "6110",  # Kontorsförbrukning
  "expense_marketing": "5910",  # Annonsering
  "expense_professional_services": "6530",  # Redovisningstjänster
  # Representation, ej avdragsgill: what this category books is nearly always a meal, which is not income-tax
  # deductible since 2017 (IL 16 kap. 2 §). 6071 (avdragsgill) is for enklare förtäring and the like (accounted#86).
  "expense_representation": "6072",
  "expense_consumables": "5460",  # Förbrukningsvaror
  "expense_vehicle": "5611",  # Drivmedel bil
  "expense_telecom": "6230",  # Datakommunikation (6200 är gruppkonto)
  "expense_bank_fees": "6570",  # Bankavgifter
  "expense_card_fees": "6570",  # Kortavgifter
  "expense_currency_exchange": "7960",  # Valutakursförluster
  "expense_other": "6991",  # Övriga avdragsgilla kostnader
}

# Income account mapping
INCOME_ACCOUNTS: dict[str, str] = {
  "income_services": "3001",  # Försäljning tjänster 25%
  "income_products": "3001",  # Försäljning varor 25% moms
  "income_other": "3999",  # Övriga rörelseintäkter (3900 är gruppkonto)
}

_VAT_EXEMPT_CATEGORIES = ("expense_bank_fees", "expense_card_fees", "expense_currency_exchange")


def _get_expense_account(category: str, entity_type: EntityType) -> str:
  """The expense account for a category, with entity-specific overrides. 7610 is a personnel cost: a form that books
  like an aktiebolag (template column 'ab') has employees and books education there; the others take the general
  external-cost account."""
  if category == "expense_education":
    return template_account_for_form(entity_type, "6991", "7610") or "6991"
  return EXPENSE_ACCOUNTS.get(category) or "6991"


def _category_nature(category: str) -> BankRowNature | None:
  """What a business category books on its own: an expense category takes money out (debit the cost account, credit the
  bank), an income category brings money in (debit the bank, credit the revenue account)."""
  if category.startswith("expense_"):
    return "expense"
  if category.startswith("income_"):
    return "income"
  return None


def is_category_reversal(category: str, amount: Any) -> bool:
  """True when a bank row runs against its category: money IN on an expense category (the supplier pays back) or money
  OUT on an income category (the customer is paid back). Such a row is the reversal of the category's own booking, never
  a booking of the opposite kind: the same accounts on the opposite sides, the moms taken back on the account it was
  booked on (swedish-daily-bookkeeping, payment-providers.md §10; swedish-invoice-compliance, invoice-rules.md §5). A
  zero amount has no direction and books as the category itself."""
  nature = _category_nature(category)
  if nature == "expense":
    return amount > 0
  if nature == "income":
    return amount < 0
  return False


def books_reverse_charge_purchase(category: str, amount: Any) -> bool:
  """Whether a reverse-charge treatment on this row books the buyer's self-assessment (fiktiv moms and the basis pair):
  only a purchase, money out on an expense category. A sale under reverse charge carries no Swedish moms in either
  direction (the buyer accounts for it), and a refund from a supplier books no set here."""
  return _category_nature(category) == "expense" and amount < 0


def _orient_business_mapping(nature: BankRowNature, reversal: bool, business_account: str, vat_treatment: str | None) -> CategoryAccountMapping:
  """The sides of a business category on a bank row: the one place the sign of the amount meets the category's nature.
  The business account sits on its own side (debit for an expense, credit for an income) and on the opposite side for a
  reversal; the bank takes the other side, and the moms stands beside the business account (bank_row_vat_lines), so a
  reversal takes the moms back on the account it was booked on:

    expense, money out   D cost     D 2641    K bank   (a purchase)
    expense, money in    D bank     K cost    K 2641   (the supplier refunds)
    income, money in     D bank     K revenue K 26x1   (a sale)
    income, money out    D revenue  D 26x1    K bank   (the customer is refunded)

  The momsdeklaration reads each box off the account's balance, so a debit on 2611 lowers ruta 10 and a debit on 3001
  lowers ruta 05 without any tag on the line."""
  business_on_debit = (nature == "expense") != reversal
  return {
    "debitAccount": business_account if business_on_debit else BANK_ACCOUNT,
    "creditAccount": BANK_ACCOUNT if business_on_debit else business_account,
    "vatTreatment": vat_treatment,
  }


def get_category_account_mapping(
  category: str,
  amount: Any,
  is_business: bool,
  entity_type: EntityType,
  vat_treatment: str | None = None,
  vat_registered: bool | None = None,
) -> CategoryAccountMapping:
  """The account mapping of a transaction category: for expenses debit the expense account and credit the bank (or
  the private account for non-business), for income debit the bank and credit the revenue account. A row against the
  category's direction is its reversal (is_category_reversal).

  `vat_registered` is company_settings.vat_registered: an explicit False resolves every rate-bearing treatment to
  exempt (no 2641, no 26xx, income on the momsfri account).
  """
  if not is_business:
    # EF: 2013 for withdrawals (uttag), 2018 for deposits (insättningar); AB: 2893 both ways; ideell förening 2890.
    private_account = owner_settlement_account(entity_type, "withdrawal" if amount < 0 else "contribution")
    return {
      "debitAccount": private_account if amount < 0 else BANK_ACCOUNT,
      "creditAccount": BANK_ACCOUNT if amount < 0 else private_account,
      "vatTreatment": None,
    }

  if category.startswith("expense_"):
    expense_account = _get_expense_account(category, entity_type)
    # Bank fees, card fees, and currency exchange are VAT-exempt in Sweden
    is_vat_exempt = category in _VAT_EXEMPT_CATEGORIES
    # Representation defaults to reduced_12 (ML 13 kap 24-25 §§, max 300 SEK/person).
    default = None if is_vat_exempt else "reduced_12" if category == "expense_representation" else "standard_25"
    resolved_vat = vat_treatment_for_registration(vat_treatment if vat_treatment is not None else default, vat_registered)
    return _orient_business_mapping("expense", is_category_reversal(category, amount), expense_account, resolved_vat)

  if category.startswith("income_"):
    from api.bookkeeping.service import get_revenue_account

    resolved_vat = vat_treatment_for_registration(vat_treatment if vat_treatment is not None else "standard_25", vat_registered)
    # The sale's treatment, legal form and nature pick the revenue account, as on an invoice. income_other stays on 3999
    # whatever its treatment (3900 är gruppkonto): other operating income is not nettoomsättning.
    income_account = (
      INCOME_ACCOUNTS["income_other"]
      if category == "income_other"
      else get_revenue_account(resolved_vat, entity_type, {"goods": category == "income_products"})
    )
    return _orient_business_mapping("income", is_category_reversal(category, amount), income_account, resolved_vat)

  # Uncategorized - default to misc expense/income based on amount
  if amount < 0:
    return {"debitAccount": "6991", "creditAccount": BANK_ACCOUNT, "vatTreatment": None}
  return {"debitAccount": BANK_ACCOUNT, "creditAccount": "3999", "vatTreatment": None}


def _js_string(value: Any) -> str:
  """`String(value)`: js_str, with the non-finite numbers as JS prints them (NaN, Infinity, -Infinity), where js_str
  answers JSON's null."""
  if is_number(value):
    f = to_double(value)
    if math.isnan(f):
      return "NaN"
    if math.isinf(f):
      return "Infinity" if f > 0 else "-Infinity"
  return js_str(value)


CATEGORY_LABELS: dict[str, str] = {
  "income_services": "Tjänsteförsäljning",
  "income_products": "Varuförsäljning",
  "income_other": "Övrig intäkt",
  "expense_equipment": "Förbrukningsinventarier",
  "expense_software": "Programvara",
  "expense_travel": "Resekostnad",
  "expense_office": "Kontorskostnad",
  "expense_marketing": "Marknadsföring",
  "expense_professional_services": "Konsulttjänst",
  "expense_education": "Utbildning",
  "expense_representation": "Representation",
  "expense_consumables": "Förbrukningsvaror",
  "expense_vehicle": "Bil & drivmedel",
  "expense_telecom": "Telefon & internet",
  "expense_bank_fees": "Bankavgift",
  "expense_card_fees": "Kortavgift",
  "expense_currency_exchange": "Valutaväxling",
  "expense_other": "Övrig kostnad",
  "private": "Privat",
  "uncategorized": "Okategoriserad",
}


def build_mapping_result_from_category(
  category: str,
  transaction: Mapping[str, Any],
  is_business: bool,
  entity_type: EntityType,
  vat_treatment: str | None = None,
  vat_amount_override: Any = None,
  vat_registered: bool | None = None,
  reverse_charge_kind: ReverseChargeKind | None = None,
) -> MappingResult:
  """Build a MappingResult from a category selection (the categorization API creates journal entries from it).

  `vat_amount_override` is the underlag's actual VAT when it differs from the rate-derived amount (a restaurant
  receipt whose dricks carries no moms). It only replaces a rate-based VAT line (standard_25/reduced_12/reduced_6),
  never fictive reverse-charge VAT, and never conjures a line for a treatment without VAT; zero is rejected (a
  document with no moms is booked with vat_treatment "exempt"). It is denominated in the TRANSACTION's currency like
  `transaction.amount`, and scaled to SEK by the same ratio the gross resolved at.

  `reverse_charge_kind` picks the basis account of a reverse-charge purchase (ruta 20 EU goods, 21 EU services, 22
  non-EU services); without one the purchase books as EU services. The basis pair is always booked here: whether the
  account the cost line finally lands on reports ruta 20-24 itself, and at which momssats, is settled with the company's
  chart by the booking door (reconcileRcBasisWithChart, rc-basis-reconcile.ts, bookkeeping.api.15).
  """
  amount = to_double(transaction["amount"])
  mapping = get_category_account_mapping(category, amount, is_business, entity_type, vat_treatment, vat_registered)

  treatment = mapping["vatTreatment"]
  has_vat_override = vat_amount_override is not None

  if has_vat_override and is_business and is_not_vat_registered(vat_registered):
    # Mirrors the supplier-invoice guard: the moms on the underlag is part of the cost for a company with no
    # deduction right, never a 2641 line.
    raise RuntimeError(
      "vat_amount cannot be booked for a company that is not VAT-registered: it has no deduction "
      + "right for input VAT (13 kap. ML 2023:200), so the moms on the underlag is part of the cost."
    )

  # Journal entry lines are SEK; transaction.amount is in transaction.currency. build_transaction_entry_lines nets
  # these VAT lines against the strict resolution of the gross, which agrees with this lenient one on every row it
  # books: the two differ only on a foreign row with no SEK value, and that row is refused there.
  abs_amount = abs(amount)
  abs_sek_amount = abs(
    to_double(currency.resolve_sek_amount(transaction["amount"], transaction.get("amount_sek"), transaction.get("currency"), transaction.get("exchange_rate")))
  )

  override = 0.0
  if has_vat_override:
    # Treatment compatibility first: an invalid override on reverse_charge is a treatment problem, not an amount one.
    if not is_business or not treatment or treatment == "reverse_charge" or get_vat_rate(treatment) <= 0:
      raise RuntimeError(
        f'vat_amount cannot be combined with vat_treatment "{treatment or "none"}": '
        + "it only overrides a rate-based VAT line (standard_25, reduced_12, reduced_6)."
      )
    # At commit time the override comes from jsonb params, so the signature guarantees no number at runtime.
    if not is_number(vat_amount_override) or not math.isfinite(to_double(vat_amount_override)) or to_double(vat_amount_override) <= 0:
      raise RuntimeError(
        f"vat_amount must be a positive number, got {_js_string(vat_amount_override)}. "
        + 'For a document with no moms, use vat_treatment "exempt" instead of vat_amount 0.'
      )
    override = to_double(vat_amount_override)
    # 25% is the highest Swedish VAT rate, so rate-extraction at 25% bounds any legitimate document VAT. The bound
    # and the override share the transaction's currency. The ceiling is the one the review asks before it sends a
    # document's moms.
    max_vat = max_vat_in_gross(abs_amount)
    if not vat_within_gross_ceiling(override, abs_amount):
      tx_currency = transaction.get("currency")
      currency_tag = f" {tx_currency}" if tx_currency and tx_currency != "SEK" else ""
      raise RuntimeError(
        f"vat_amount {js_number(override)} exceeds the maximum possible Swedish VAT on {js_number(abs_amount)}{currency_tag} "
        + f"({js_number(max_vat)}{currency_tag} at 25%). vat_amount is denominated in the transaction's currency, like belopp. "
        + "Check the underlag: the override must be the document's actual moms."
      )

  # A row against the category's direction: the reversal of its own booking.
  reversal = is_business and is_category_reversal(category, amount)

  # A supplier refund under reverse charge books gross on this path, no reversed set: the Swedish skills state no posting
  # for it, and changing that is a tax decision for the operators (Accounted's decision of 2026-10-10, crm#1136). Money
  # out on an income category is a refund of a sale that carried no Swedish moms, so it books none either.
  nature = _category_nature(category)
  vat_lines = (
    bank_row_vat_lines(
      treatment=treatment,
      abs_sek=abs_sek_amount,
      nature=nature,
      reversal=reversal,
      reverse_charge_kind=reverse_charge_kind,
      # The override scaled from the transaction's currency to SEK by the ratio the gross resolved at. abs_amount > 0 is
      # guaranteed here: a positive override on a zero-amount transaction already failed the ceiling above.
      vat_amount=round_ore_double(override * (abs_sek_amount / abs_amount)) if has_vat_override else None,
    )
    if is_business and nature and (treatment != "reverse_charge" or books_reverse_charge_purchase(category, amount))
    else []
  )

  tx_description = js_str(transaction.get("description"))
  description = f"{CATEGORY_LABELS.get(category) or category}: {tx_description}" if is_business else f"Privat: {tx_description}"

  result: MappingResult = {
    "rule": None,
    "debit_account": mapping["debitAccount"],
    "credit_account": mapping["creditAccount"],
    "risk_level": "LOW",
    "confidence": from_double(1.0),  # User explicitly categorized
    "requires_review": False,
    "default_private": not is_business,
    "vat_lines": vat_lines,
    "description": description,
  }
  if reversal:
    # A refund books the category's accounts on the opposite sides. Learned as a rule or a counterparty template, that
    # pair would propose every later purchase or sale from the same counterparty backwards, so no learner takes it.
    result["direction_mismatch"] = True
  return result


def get_expense_account_for_category(category: str) -> str | None:
  """The expense account number for a category (for creating mapping rules)."""
  if category == "expense_education":
    return "6991"
  return EXPENSE_ACCOUNTS.get(category) or None


def get_default_account_for_category(category: str, entity_type: EntityType) -> str:
  """The default account number for a category: the expense account (debit side) for expense categories, the revenue
  account (credit side) for income categories, the entity-specific private account for private, else 6991."""
  if category == "private":
    return owner_settlement_account(entity_type, "withdrawal")
  if category.startswith("expense_"):
    return _get_expense_account(category, entity_type)
  if category.startswith("income_"):
    return INCOME_ACCOUNTS.get(category) or "3999"
  # uncategorized
  return "6991"


def _default_vat_treatment_for_category(category: str) -> str | None:
  if category in ("private", "uncategorized"):
    return None
  if category in _VAT_EXEMPT_CATEGORIES:
    return None
  # Representation defaults to reduced_12 (ML 13 kap 24-25 §§, max 300 SEK/person).
  if category == "expense_representation":
    return "reduced_12"
  return "standard_25"


def get_default_vat_treatment_for_category(category: str, vat_registered: bool | None = None) -> str | None:
  """The default VAT treatment for a category: None for bank fees, card fees, currency exchange, private and
  uncategorized; reduced_12 for representation; standard_25 otherwise; resolved to exempt for a company that is not
  VAT-registered."""
  return vat_treatment_for_registration(_default_vat_treatment_for_category(category), vat_registered)
