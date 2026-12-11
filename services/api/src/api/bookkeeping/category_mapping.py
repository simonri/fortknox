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
from api.bookkeeping.vat_entries import (
  DEFAULT_REVERSE_CHARGE_KIND,
  ReverseChargeKind,
  cost_account_reports_rc_basis,
  generate_reverse_charge_purchase_lines,
  get_vat_rate,
)
from api.bookkeeping.vat_registration import is_not_vat_registered, vat_treatment_for_registration
from api.common.js_error import is_number, js_str
from api.common.js_json import js_number
from api.common.shared_types import EntityType, MappingResult, VatJournalLine
from api.companies.entity_type import by_entity_type, owner_settlement_account
from api.money import from_double, round_ore_double, to_double


class CategoryAccountMapping(TypedDict):
  debitAccount: str
  creditAccount: str
  vatTreatment: str | None
  vatDebitAccount: str | None
  vatCreditAccount: str | None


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
  "expense_representation": "6071",  # Representation, avdragsgill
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
  """The expense account for a category, with entity-specific overrides. 7610 is a personnel cost: only a form with
  employees by default books education there; the others take the general external-cost account."""
  if category == "expense_education":
    return by_entity_type(
      entity_type,
      {"aktiebolag": "7610", "enskild_firma": "6991", "ideell_forening": "6991", "ekonomisk_forening": "7610", "bostadsrattsforening": "7610"},
    )
  return EXPENSE_ACCOUNTS.get(category) or "6991"


def _get_income_account(category: str, vat_treatment: Any = None) -> str:
  """The income account for a category, resolving by VAT treatment. BAS mandates revenue account segregation by VAT
  rate: 3001=25%, 3002=12%, 3003=6%, 3305=Export, 3308=EU services, 3004=Exempt."""
  if category == "income_other":
    return "3999"
  if vat_treatment:
    by_treatment = {
      "standard_25": "3001",
      "reduced_12": "3002",
      "reduced_6": "3003",
      "export": "3305",
      "reverse_charge": "3308",
      "exempt": "3004",
    }
    if vat_treatment in by_treatment:
      return by_treatment[vat_treatment]
  return INCOME_ACCOUNTS.get(category) or "3999"


def _output_vat_account(treatment: Any) -> str | None:
  return {"standard_25": "2611", "reduced_12": "2621", "reduced_6": "2631"}.get(treatment) if isinstance(treatment, str) else None


def get_category_account_mapping(
  category: str,
  amount: Any,
  is_business: bool,
  entity_type: EntityType,
  vat_treatment: str | None = None,
  vat_registered: bool | None = None,
) -> CategoryAccountMapping:
  """The account mapping of a transaction category: for expenses debit the expense account and credit the bank (or
  the private account for non-business), for income debit the bank and credit the revenue account.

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
      "vatDebitAccount": None,
      "vatCreditAccount": None,
    }

  if category.startswith("expense_"):
    expense_account = _get_expense_account(category, entity_type)
    # Bank fees, card fees, and currency exchange are VAT-exempt in Sweden
    is_vat_exempt = category in _VAT_EXEMPT_CATEGORIES
    # Representation defaults to reduced_12 (ML 13 kap 24-25 §§, max 300 SEK/person).
    default = None if is_vat_exempt else "reduced_12" if category == "expense_representation" else "standard_25"
    resolved_vat = vat_treatment_for_registration(vat_treatment if vat_treatment is not None else default, vat_registered)
    if amount > 0:
      # Incoming refund: bank receives money, expense account is reduced (credited); ingående moms is reversed.
      return {
        "debitAccount": BANK_ACCOUNT,
        "creditAccount": expense_account,
        "vatTreatment": resolved_vat,
        "vatDebitAccount": None,
        "vatCreditAccount": "2641" if resolved_vat else None,
      }
    return {
      "debitAccount": expense_account,
      "creditAccount": BANK_ACCOUNT,
      "vatTreatment": resolved_vat,
      "vatDebitAccount": "2641" if resolved_vat else None,  # Debiterad ingående moms
      "vatCreditAccount": None,
    }

  if category.startswith("income_"):
    resolved_vat = vat_treatment_for_registration(vat_treatment if vat_treatment is not None else "standard_25", vat_registered)
    # A non-registered company's sale carries no moms, which is what the exempt revenue account (3004) says; a
    # registered company keeps the static fallback for an omitted treatment.
    income_account = _get_income_account(category, resolved_vat if is_not_vat_registered(vat_registered) else vat_treatment)
    return {
      "debitAccount": BANK_ACCOUNT,
      "creditAccount": income_account,
      "vatTreatment": resolved_vat,
      "vatDebitAccount": None,
      "vatCreditAccount": _output_vat_account(resolved_vat),
    }

  # Uncategorized - default to misc expense/income based on amount
  if amount < 0:
    return {"debitAccount": "6991", "creditAccount": BANK_ACCOUNT, "vatTreatment": None, "vatDebitAccount": None, "vatCreditAccount": None}
  return {"debitAccount": BANK_ACCOUNT, "creditAccount": "3999", "vatTreatment": None, "vatDebitAccount": None, "vatCreditAccount": None}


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


def _vat_line(account_number: str, debit: float, credit: float, description: str) -> VatJournalLine:
  return {"account_number": account_number, "debit_amount": from_double(float(debit)), "credit_amount": from_double(float(credit)), "description": description}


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
  non-EU services); without one the purchase books as EU services. When the cost account is itself a basis account
  the pair is left out.
  """
  amount = to_double(transaction["amount"])
  mapping = get_category_account_mapping(category, amount, is_business, entity_type, vat_treatment, vat_registered)

  vat_lines: list[VatJournalLine] = []
  treatment = mapping["vatTreatment"]
  has_vat_override = vat_amount_override is not None

  if has_vat_override and is_business and is_not_vat_registered(vat_registered):
    # Mirrors the supplier-invoice guard: the moms on the underlag is part of the cost for a company with no
    # deduction right, never a 2641 line.
    raise RuntimeError(
      "vat_amount cannot be booked for a company that is not VAT-registered: it has no deduction "
      + "right for input VAT (13 kap. ML 2023:200), so the moms on the underlag is part of the cost."
    )

  # Journal entry lines are SEK; transaction.amount is in transaction.currency. The lenient resolver agrees with
  # build_transaction_entry_lines, which nets these VAT lines against the same resolution of the gross.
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
    # and the override share the transaction's currency.
    max_vat = round_ore_double(abs_amount * 0.25 / 1.25)
    if override > max_vat:
      tx_currency = transaction.get("currency")
      currency_tag = f" {tx_currency}" if tx_currency and tx_currency != "SEK" else ""
      raise RuntimeError(
        f"vat_amount {js_number(override)} exceeds the maximum possible Swedish VAT on {js_number(abs_amount)}{currency_tag} "
        + f"({js_number(max_vat)}{currency_tag} at 25%). vat_amount is denominated in the transaction's currency, like belopp. "
        + "Check the underlag: the override must be the document's actual moms."
      )

  if is_business and treatment:
    vat_rate = get_vat_rate(treatment)
    if treatment == "reverse_charge" and amount < 0:
      # Reverse charge: the complete set, fiktiv moms (2645/2614) AND the basis pair (45xx/4598) for ruta 20-22, 25%
      # of the SEK value.
      for rcl in generate_reverse_charge_purchase_lines(
        base=abs_sek_amount,
        kind=reverse_charge_kind or DEFAULT_REVERSE_CHARGE_KIND,
        basis_base=0 if cost_account_reports_rc_basis(mapping["debitAccount"]) else abs_sek_amount,
      ):
        vat_lines.append(_vat_line(rcl["account_number"], rcl["debit_amount"], rcl["credit_amount"], rcl.get("line_description") or ""))
    elif vat_rate > 0:
      # An override scales from the transaction currency to SEK by the ratio the gross resolved at.
      if has_vat_override:
        vat_amount = round_ore_double(override * (abs_sek_amount / abs_amount))
      else:
        vat_amount = round_ore_double(abs_sek_amount * vat_rate / (1 + vat_rate))
      pct = js_number(vat_rate * 100)
      if vat_amount > 0 and amount < 0 and mapping["vatDebitAccount"]:
        # Expense: ingående moms (deductible VAT).
        desc = "Ingående moms (enligt underlag)" if has_vat_override else f"Ingående moms {pct}%"
        vat_lines.append(_vat_line(mapping["vatDebitAccount"], vat_amount, 0, desc))
      elif vat_amount > 0 and amount > 0 and mapping["vatCreditAccount"]:
        # Income output VAT, or an expense refund reversing ingående moms (2641 = reversed ingående moms,
        # 2611/2621/2631 = utgående moms).
        if mapping["vatCreditAccount"] == "2641":
          desc = "Återföring ingående moms (enligt underlag)" if has_vat_override else f"Återföring ingående moms {pct}%"
        else:
          desc = "Utgående moms (enligt underlag)" if has_vat_override else f"Utgående moms {pct}%"
        vat_lines.append(_vat_line(mapping["vatCreditAccount"], 0, vat_amount, desc))

  tx_description = js_str(transaction.get("description"))
  description = f"{CATEGORY_LABELS.get(category) or category}: {tx_description}" if is_business else f"Privat: {tx_description}"

  return {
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
