"""src/lib/invoices/payment-accounts.ts (ported early by invoicing.api.01): the payee an invoice prints and whether
the customer can pay to it.

Accounts are mappings with the ten InvoicePaymentAccount keys; company settings are the company_settings row as a
mapping. Messages are Accounted's, verbatim.
"""

import re
from collections.abc import Mapping
from typing import Any

from api.bookkeeping.credit_note_state import is_credit_note_document
from api.common.shared_types import CURRENCIES

INVOICE_PAYMENT_ACCOUNT_CURRENCIES: tuple[str, ...] = tuple(CURRENCIES)

PAYMENT_FIELDS: tuple[str, ...] = (
  "bank_name",
  "clearing_number",
  "account_number",
  "bankgiro",
  "plusgiro",
  "swish",
  "iban",
  "bic",
  "bank_code",
  "foreign_account_number",
)

NON_IBAN_CURRENCIES: tuple[str, ...] = ("USD", "GBP")
"""Currencies whose domestic banking systems do not use IBAN (USD: ABA routing number, GBP: sort code)."""


def is_non_iban_currency(currency: str | None) -> bool:
  return currency in NON_IBAN_CURRENCIES


def bank_code_label_key(currency: str) -> str:
  """The routing identifier's name per currency, for labels and messages."""
  if currency == "USD":
    return "routing_number"
  if currency == "GBP":
    return "sort_code"
  return "bank_code"


def has_non_iban_foreign_routing(account: Mapping[str, Any] | None) -> bool:
  """True when a foreign account is fully identified WITHOUT an IBAN."""
  return bool(account and account.get("bank_code") and account.get("foreign_account_number") and account.get("bic"))


def _clean(value: Any) -> str | None:
  if not isinstance(value, str):
    return None
  trimmed = value.strip()
  return trimmed or None


def _no_ws(value: str | None) -> str | None:
  return re.sub(r"\s", "", value) if value is not None else None


def legacy_sek_invoice_payment_account(company: Mapping[str, Any]) -> dict[str, str | None]:
  return {
    "bank_name": _clean(company.get("bank_name")),
    "clearing_number": _clean(company.get("clearing_number")),
    "account_number": _clean(company.get("account_number")),
    "bankgiro": _clean(company.get("bankgiro")),
    "plusgiro": _clean(company.get("plusgiro")),
    "swish": _clean(company.get("swish")),
    "iban": _clean(company.get("iban")),
    "bic": _clean(company.get("bic")),
    "bank_code": None,
    "foreign_account_number": None,
  }


def normalize_invoice_payment_account(account: Mapping[str, Any]) -> dict[str, str | None]:
  iban = _no_ws(_clean(account.get("iban")))
  bic = _no_ws(_clean(account.get("bic")))
  return {
    "bank_name": _clean(account.get("bank_name")),
    "clearing_number": _clean(account.get("clearing_number")),
    "account_number": _clean(account.get("account_number")),
    "bankgiro": _clean(account.get("bankgiro")),
    "plusgiro": _clean(account.get("plusgiro")),
    "swish": _clean(account.get("swish")),
    "iban": iban.upper() if iban is not None else None,
    "bic": bic.upper() if bic is not None else None,
    "bank_code": _no_ws(_clean(account.get("bank_code"))),
    "foreign_account_number": _no_ws(_clean(account.get("foreign_account_number"))),
  }


def resolve_invoice_payment_account(
  company: Mapping[str, Any], currency: str | None, override: Mapping[str, Any] | None = None
) -> dict[str, str | None] | None:
  """The payee an invoice prints: the invoice's own frozen payee, else the company's account for the currency, else
  (SEK only) the legacy flat bank columns."""
  if override:
    return normalize_invoice_payment_account(override)
  configured = (company.get("invoice_payment_accounts") or {}).get(currency)
  if configured:
    return normalize_invoice_payment_account(configured)
  return legacy_sek_invoice_payment_account(company) if currency == "SEK" else None


def summarize_invoice_payment_account(account: Mapping[str, Any] | None) -> str:
  """One line of what an account prints: "BG 5050-1234 · Swish 1234567890 · IBAN SE12 3456 ..."."""
  if not account:
    return ""
  parts: list[str] = []
  if account.get("bankgiro"):
    parts.append(f"BG {account['bankgiro']}")
  if account.get("plusgiro"):
    parts.append(f"PG {account['plusgiro']}")
  if account.get("clearing_number") and account.get("account_number"):
    parts.append(f"{account['clearing_number']}-{account['account_number']}")
  if account.get("swish"):
    parts.append(f"Swish {account['swish']}")
  if account.get("iban"):
    # Lazy: company_helpers pulls in bookkeeping, which reaches invoices.service -> payment_rows -> this module.
    from api.companies.company_helpers import format_iban_groups

    parts.append(f"IBAN {format_iban_groups(account['iban'])}")
  if not account.get("iban") and account.get("bank_code") and account.get("foreign_account_number"):
    parts.append(f"{account['bank_code']} {account['foreign_account_number']}")
  return " · ".join(parts)


def printed_legacy_sek_account(company: Mapping[str, Any]) -> dict[str, str | None] | None:
  if (company.get("invoice_payment_accounts") or {}).get("SEK"):
    return None
  account = resolve_invoice_payment_account(company, "SEK")
  return account if has_usable_invoice_payment_account(account, "SEK") else None


def has_usable_invoice_payment_account(account: Mapping[str, Any] | None, currency: str | None) -> bool:
  if not account:
    return False
  if currency != "SEK":
    return bool(account.get("iban")) or (is_non_iban_currency(currency) and has_non_iban_foreign_routing(account))
  return bool(
    account.get("iban")
    or account.get("bankgiro")
    or account.get("plusgiro")
    or account.get("swish")
    or (account.get("clearing_number") and account.get("account_number"))
  )


def invoice_requires_payment_account(invoice: Mapping[str, Any]) -> bool:
  return (
    not is_credit_note_document(invoice)
    and invoice.get("document_type") != "delivery_note"
    and invoice.get("document_type") != "proforma"
    # A quote (offert) is never a payment request: nothing to pay to.
    and invoice.get("document_type") != "quote"
  )


def has_required_invoice_payment_account(company: Mapping[str, Any], invoice: Mapping[str, Any]) -> bool:
  return not invoice_requires_payment_account(invoice) or has_usable_invoice_payment_account(
    resolve_invoice_payment_account(company, invoice.get("currency"), invoice.get("payment_details")), invoice.get("currency")
  )


def describe_missing_invoice_payment_account(currency: str) -> dict[str, str]:
  """What "payment account missing" means for THIS currency, in the user's words (#2126)."""
  if currency == "SEK":
    return {
      "sv": "Fakturan saknar betalningsuppgifter: företaget har inget bankgiro, plusgiro, Swish-nummer eller bankkonto att skriva på fakturan. "
      + "Lägg till ett under Inställningar → Försäljning → Fakturor och försök igen.",
      "en": "The invoice has no payment details: the company has no bankgiro, plusgiro, Swish number or bank account to print on the invoice. "
      + "Add one under Inställningar → Försäljning → Fakturor (Settings → Sales → Invoices) and try again.",
    }
  # The gap is almost always the choice, not a missing account (crm#1273): the company's SEK account with an IBAN can be
  # the payee, and "a payment account for EUR" sent people looking for an account in EUR. Name the setting and each step
  # on the way there.
  routing = "routing number" if currency == "USD" else "sort code"
  routing_sv = f" (eller {routing}, kontonummer och BIC)" if is_non_iban_currency(currency) else ""
  routing_en = f" (or its {routing}, account number and BIC)" if is_non_iban_currency(currency) else ""
  return {
    "sv": f"Fakturan är i {currency}, men inget bankkonto är valt för {currency}. Det kan vara företagets vanliga konto i SEK: "
    + "kunden betalar till kontots IBAN. Gå till Inställningar → Försäljning → Fakturor, Bankkonton för kundfakturor: "
    + f"fyll i kontots IBAN{routing_sv} om det saknas, lägg till {currency} under Lägg till valuta och välj kontot som Standard {currency}. "
    + "Försök sedan igen.",
    "en": f"The invoice is in {currency}, but no bank account is chosen for {currency}. It can be the company's usual SEK account: "
    + "the customer pays to its IBAN. Go to Inställningar → Försäljning → Fakturor (Settings → Sales → Invoices), "
    + f"Bank accounts for customer invoices: fill in the account's IBAN{routing_en} if it is missing, add {currency} under Add currency "
    + f"and choose the account as Default {currency}. Then try again.",
  }


def is_invoice_payment_account_currency(value: Any) -> bool:
  return isinstance(value, str) and value in INVOICE_PAYMENT_ACCOUNT_CURRENCIES


class InvoicePaymentAccountMissingError(Exception):
  code = "INVOICE_SEND_PAYMENT_ACCOUNT_MISSING"

  def __init__(self, currency: str) -> None:
    super().__init__(f"Invoice payment account is missing for {currency}.")
    self.currency = currency


def assert_invoice_payment_account_for_render(company: Mapping[str, Any], currency: str, override: Mapping[str, Any] | None = None) -> None:
  if not has_usable_invoice_payment_account(resolve_invoice_payment_account(company, currency, override), currency):
    raise InvoicePaymentAccountMissingError(currency)


def company_with_invoice_payment_account(company: Mapping[str, Any], currency: str | None, override: Mapping[str, Any] | None = None) -> dict[str, Any]:
  """The invoice render settings with only the matching payment account: a foreign invoice never inherits the legacy
  SEK payment details, and `override` is the invoice's own frozen payee."""
  account = resolve_invoice_payment_account(company, currency, override)
  return {**company, **{f: (account or {}).get(f) for f in PAYMENT_FIELDS}}
