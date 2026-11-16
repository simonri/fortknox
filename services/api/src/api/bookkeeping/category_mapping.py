"""Maps a TransactionCategory to BAS accounts for journal entry creation (port of lib/bookkeeping/category-mapping.ts,
in part: getCategoryAccountMapping with its EXPENSE_ACCOUNTS / INCOME_ACCOUNTS tables and the getExpenseAccount /
getIncomeAccount helpers, ported early by bookkeeping.api.03, whose booking-template test books the same ekonomisk
förening course through a template and through the category mapping; buildMappingResultFromCategory and the rest
stay with bookkeeping.api.04).

Account mapping follows the Swedish BAS kontoplan (1xxx assets, 2xxx equity and liabilities, 3xxx revenue, 4xxx cost
of goods sold, 5xxx-6xxx external expenses, 7xxx personnel, 8xxx financial items). Private/owner transaction
accounts live in api.companies.entity_type (owner_settlement_account): EF 2013/2018, AB 2893, ideell förening 2890.
"""

from typing import Any, TypedDict

from api.bookkeeping.vat_registration import is_not_vat_registered, vat_treatment_for_registration
from api.common.shared_types import EntityType
from api.companies.entity_type import by_entity_type, owner_settlement_account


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
      {"aktiebolag": "7610", "enskild_firma": "6991", "ideell_forening": "6991", "ekonomisk_forening": "7610"},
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
