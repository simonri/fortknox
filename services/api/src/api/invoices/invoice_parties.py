"""src/lib/invoices/invoice-parties.ts (ported early by invoicing.delta.03): the seller's and the buyer's name and
address on a faktura, as mervärdesskattelagen (2023:200) 17 kap. asks for them (crm#2080):

  - 24 § p.5-6: a faktura issued under 10, 11 or 14 § states the seller's and the buyer's full name and address.
  - 10 and 11 §§: that is every sale to a business or another legal person, and a sale to a private person only for
    construction or installation work (11 § p.3), a new means of transport or a distance sale into Sweden. A private buyer
    is asked for here when a line carries a ROT or grön teknik deduction; any other invoice to a private person is
    outside 24 §.
  - 12 §: no invoice is needed for most exempt supplies. A domestic sale on which a VAT-registered seller charges no VAT is
    such an exempt supply, so it is not asked either.
  - 26 §: a förenklad faktura may be issued when the total is at most 4 000 kr including moms (p.1), for a credit note
    (p.3, never asked here) or by a seller under the small-business exemption of 18 kap. (p.4): a seller outside the VAT
    register.
  - 27 §: never where the buyer in another EU country pays the VAT: a reverse-charge sale, or an EU business buying from a
    seller outside the VAT register. A domestic reverse charge is not excluded.
  - 28 §: a förenklad faktura identifies the seller and needs nothing about the buyer.

So issuing refuses a missing name or address only where a full faktura is required, and says so where a förenklad faktura
goes out without it. issuable (issue_and_book.py) asks this for every door that issues through it."""

from collections.abc import Mapping
from typing import Any, Final, Literal

from api.common.zod import js_trim
from api.currency.currency_utils import resolve_sek_amount_or_null
from api.invoices.seller_vat_number import invoice_requires_seller_vat_number
from api.money import to_double
from api.vat import service as vat

# The note on a förenklad faktura issued without the seller's name or address, the same words on every door that says it
# (the API's warnings, the MCP staged note); the dashboard says it through invoice_parties.seller_simplified.
SELLER_ADDRESS_MISSING_WARNING: Final = {
  "code": "SELLER_ADDRESS_MISSING",
  "message_sv": (
    "Företagets namn eller adress saknas, så fakturan blev en förenklad faktura utan säljarens adress (ML 17 kap. 26 och 28 §§). "
    + "Fyll i dem under Inställningar → Företagsuppgifter för att nästa faktura ska bli fullständig."
  ),
  "message_en": (
    "The company's name or address is missing, so the invoice is a förenklad faktura without the seller's address (ML 17 kap. 26 and 28 §§). "
    + "Fill them in under Inställningar → Företagsuppgifter (Settings → Company details) for a full invoice."
  ),
}

# The same for the buyer; the dashboard says it through invoice_parties.buyer_simplified.
BUYER_ADDRESS_MISSING_WARNING: Final = {
  "code": "BUYER_ADDRESS_MISSING",
  "message_sv": (
    "Kundens namn eller adress saknas, så fakturan blev en förenklad faktura utan köparens uppgifter (ML 17 kap. 26 och 28 §§). "
    + "Lägg till dem på kunden för att nästa faktura ska bli fullständig."
  ),
  "message_en": (
    "The customer's name or address is missing, so the invoice is a förenklad faktura without the buyer's details (ML 17 kap. 26 and 28 §§). "
    + "Add them to the customer for a full invoice."
  ),
}

# The most a förenklad faktura may total, in kronor including moms (ML 17 kap. 26 § p.1).
SIMPLIFIED_INVOICE_MAX_SEK: Final = 4000

# 'seller_missing' / 'buyer_missing': refused (a full faktura without that party's name or address, or a förenklad one with
# nothing that identifies the company). '*_simplified': a förenklad faktura without it, a warning.
type InvoicePartiesVerdict = Literal["ok", "seller_missing", "buyer_missing", "seller_missing_simplified", "buyer_missing_simplified"]

# The deductions for construction or installation work on a home (ML 17 kap. 11 § p.3).
_CONSTRUCTION_DEDUCTIONS: Final = frozenset(("rot", "gron_teknik"))

# The treatments of a domestic sale, on which a VAT-registered seller charges Swedish VAT unless it is exempt.
_DOMESTIC_TREATMENTS: Final = frozenset(("standard_25", "reduced_12", "reduced_6", "exempt"))


def _stated(value: Any) -> bool:
  return bool(js_trim(value or ""))


def has_postal_address(address: Mapping[str, Any]) -> bool:
  """hasPostalAddress. On a faktura that is a postal address, a place post is delivered to such as a street or a box
  address (Skatteverket, ställningstagande 2025-12-16, dnr 8-399536-2025): a street line with the postal code or the town,
  or the postal code and the town without a street (a company's own postal code). A town, a postal code or a state alone is
  not one."""
  street = _stated(address.get("address_line1")) or _stated(address.get("address_line2"))
  postal_code = _stated(address.get("postal_code"))
  town = _stated(address.get("city"))
  return (street and (postal_code or town)) or (postal_code and town)


def _exempt_domestic_sale(invoice: Mapping[str, Any], seller: Mapping[str, Any]) -> bool:
  """A VAT-registered seller's domestic sale whose every priced line is at 0 %: an exempt supply (10 kap.). Decided from
  the line rates, not the rounded VAT total, so a taxable line whose VAT rounds to 0,00 kr keeps the sale taxable."""
  items = invoice.get("items")
  if seller.get("vat_registered") is False or invoice.get("vat_treatment") not in _DOMESTIC_TREATMENTS or items is None:
    return False
  priced = [item for item in items if item.get("line_type") != "text"]
  return len(priced) > 0 and all(item.get("vat_rate") is not None and to_double(item["vat_rate"]) == 0 for item in priced)


def _full_content_rules_apply(invoice: Mapping[str, Any], customer: Mapping[str, Any], seller: Mapping[str, Any]) -> bool:
  """Whether 17 kap. 24 § asks for the parties at all. Lines the caller did not load leave the invoice asked for, as
  construction work and a taxable sale would be."""
  if _exempt_domestic_sale(invoice, seller):
    return False
  if customer.get("customer_type") != "individual":
    return True
  items = invoice.get("items")
  if items is None:
    return True
  return any(item.get("deduction_type") in _CONSTRUCTION_DEDUCTIONS for item in items)


def _is_eu_business_abroad(customer: Mapping[str, Any]) -> bool:
  """An EU business in another EU country (or of no stated country)."""
  if customer.get("customer_type") != "eu_business":
    return False
  country = vat.normalize_country_code(customer.get("country"))
  return country is None or (country != "SE" and vat.is_eu_vat_area_country(country))


def _simplified_invoice_allowed(invoice: Mapping[str, Any], customer: Mapping[str, Any], seller: Mapping[str, Any]) -> bool:
  """Whether a förenklad faktura is allowed for this sale (17 kap. 26-27 §§). An amount that cannot be stated in kronor is
  not shown to be within the limit."""
  # 27 §: the buyer in another EU country pays the VAT.
  if invoice.get("vat_treatment") == "reverse_charge":
    return False
  if seller.get("vat_registered") is False:
    # A seller outside the VAT register charges no VAT, so its treatment says nothing of where the sale is taxed: an EU
    # business buys a service supplied, and taxed on the buyer, in its own country (27 § p.2, 7 §).
    return not _is_eu_business_abroad(customer)
  total_sek = resolve_sek_amount_or_null(invoice["total"], invoice.get("total_sek"), invoice.get("currency"), invoice.get("exchange_rate"))
  return total_sek is not None and total_sek <= SIMPLIFIED_INVOICE_MAX_SEK


def _seller_identified(seller: Mapping[str, Any]) -> bool:
  """Something on the faktura that identifies the company (28 § p.2): its name, organisationsnummer or
  momsregistreringsnummer."""
  return any(_stated(seller.get(key)) for key in ("company_name", "org_number", "vat_number"))


def invoice_parties_verdict(invoice: Mapping[str, Any], customer: Mapping[str, Any] | None, seller: Mapping[str, Any]) -> InvoicePartiesVerdict:
  """invoicePartiesVerdict: the parties a faktura must name, for this draft. `customer` None means the caller did not
  select it, which says nothing about who the buyer is; a draft with no customer at all is refused before this
  (invoice_lacks_customer)."""
  # The documents ML 17 kap. 24 § applies to: not a credit note, quote, proforma or följesedel.
  if not invoice_requires_seller_vat_number(invoice):
    return "ok"
  if not customer or not _full_content_rules_apply(invoice, customer, seller):
    return "ok"
  simplified = _simplified_invoice_allowed(invoice, customer, seller)
  seller_named = _stated(seller.get("company_name")) and has_postal_address(seller)
  buyer_named = _stated(customer.get("name")) and has_postal_address(customer)
  if not seller_named and (not simplified or not _seller_identified(seller)):
    return "seller_missing"
  if not buyer_named and not simplified:
    return "buyer_missing"
  if not seller_named:
    return "seller_missing_simplified"
  if not buyer_named:
    return "buyer_missing_simplified"
  return "ok"


def simplified_invoice_warning(verdict: InvoicePartiesVerdict) -> dict[str, str] | None:
  """simplifiedInvoiceWarning: the note a förenklad faktura goes out with, or None."""
  if verdict == "seller_missing_simplified":
    return SELLER_ADDRESS_MISSING_WARNING
  if verdict == "buyer_missing_simplified":
    return BUYER_ADDRESS_MISSING_WARNING
  return None
