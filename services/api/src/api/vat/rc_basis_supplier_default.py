"""Where the momsdeklaration's Korrigera starts the supplier type of a verifikat whose fiktiv moms lacks its basis
(src/lib/vat/rc-basis-supplier-default.ts, FK004, crm#1431). The person still picks; this only decides the picker's first value.

The basis box follows where the seller is (ML 6 kap. 34 §, huvudregeln): a service from another EU country is ruta 21
(4535-4537), from outside the EU ruta 22 (4531-4533). Each verifikat starts from the best country signal it has, the first that
answers wins:
  1. the supplier card behind a supplier-invoice verifikat: its country, else its VAT number's prefix (seller_country), and its
     supplier type unless that is the column default swedish_business. A card whose country and type disagree answers nothing;
  2. the counterpart directory (the seed's merchants, match_seed_text) on the bank row's merchant name and texts, then the
     verifikat's description. A brand the booking-template catalog books in the other box than the directory places it answers
     nothing: those are the vendors that also bill from an EU entity, whose box waits on a product call (crm#1028).
Another EU country starts on eu_business, a country outside the EU on non_eu_business. Sweden starts on nothing: omvänd
skattskyldighet inom landet covers only the goods and services of ML 16 kap. (bygg, skrot, mobiltelefoner and the like), so
fiktiv moms beside a Swedish seller is asked, never assumed. No signal starts on nothing too, and the row cannot be corrected
until the person picks.

An IBAN is never read: it names the country of the bank that collects the money, which for a foreign seller is often not its own.
"""

from collections.abc import Mapping, Sequence
from functools import cache
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.booking_templates import BOOKING_TEMPLATES
from api.common.zod import js_trim
from api.parties.directory import match_seed_text
from api.parties.directory_seed import DirectoryEntry
from api.vat.country_codes import normalize_country_code
from api.vat.repository import RcBasisSourceRepository
from api.vat.seller_country import SupplierTypeForRegion, region_of_country, seller_country, supplier_type_for_region

# A supplier type Korrigera may start on: never the Swedish one (see the module docstring).
type RcBasisPreselectedSupplierType = Literal["eu_business", "non_eu_business"]


class RcBasisSupplierDefault(TypedDict):
  supplierType: RcBasisPreselectedSupplierType
  country: str | None  # ISO 3166-1 alpha-2 the default was read from; None when only the supplier card's type said it.
  source: Literal["supplier_card", "directory"]


def preselected_supplier_type_for_country(country: str | None) -> RcBasisPreselectedSupplierType | None:
  """preselectedSupplierTypeForCountry: the supplier type a seller's country starts Korrigera on, or None for Sweden and an unknown
  country."""
  code = normalize_country_code(country)
  if not code:
    return None
  supplier_type = supplier_type_for_region(region_of_country(code))
  return None if supplier_type == "swedish_business" else supplier_type


def supplier_card_default(card: Mapping[str, Any] | None) -> RcBasisSupplierDefault | None:
  """supplierCardDefault: what a supplier card ({country, vat_number, supplier_type}) says, by the order in the module docstring;
  None when it says nothing or contradicts itself."""
  if card is None:
    return None
  country = normalize_country_code(card["country"]) or seller_country({"vatNumber": card["vat_number"]})["country"]
  # swedish_business is what every card gets unless someone chose otherwise: it says nothing.
  chosen: RcBasisPreselectedSupplierType | None = card["supplier_type"] if card["supplier_type"] in ("eu_business", "non_eu_business") else None
  if country:
    region_type = supplier_type_for_region(region_of_country(country))
    if (chosen and chosen != region_type) or region_type == "swedish_business":
      return None
    return {"supplierType": region_type, "country": country, "source": "supplier_card"}
  return {"supplierType": chosen, "country": None, "source": "supplier_card"} if chosen else None


@cache
def _catalog_supplier_types() -> dict[str, set[SupplierTypeForRegion]]:
  """The supplier types the booking-template catalog books each keyword of a foreign or domestic reverse-charge purchase template
  in. A leading '=' only says how the keyword matches."""
  by_keyword: dict[str, set[SupplierTypeForRegion]] = {}
  for template in BOOKING_TEMPLATES:
    if template["direction"] != "expense" or template["vat_treatment"] != "reverse_charge":
      continue
    supplier_type = template.get("reverse_charge_supplier_type") or "eu_business"
    for keyword in template["keywords"]:
      by_keyword.setdefault(keyword.removeprefix("=").lower(), set()).add(supplier_type)
  return by_keyword


def _catalog_contradicts(entry: DirectoryEntry, supplier_type: SupplierTypeForRegion) -> bool:
  """Whether the catalog books any of the brand's names as a purchase from a seller of another type."""
  catalog = _catalog_supplier_types()
  return any(catalog.get(pattern.lower(), set()) - {supplier_type} for pattern in entry.patterns)


def directory_supplier_default(texts: Sequence[str | None]) -> RcBasisSupplierDefault | None:
  """directorySupplierDefault: what the counterpart directory says about the first of the texts that names a merchant it knows."""
  for text in texts:
    if not text or not js_trim(text):
      continue
    entry = match_seed_text(text)
    # A rail, a bank or an authority is not the seller of the service.
    if entry is None or entry.kind != "merchant":
      continue
    country = normalize_country_code(entry.country)
    if not country:
      return None
    supplier_type = supplier_type_for_region(region_of_country(country))
    if supplier_type == "swedish_business" or _catalog_contradicts(entry, supplier_type):
      return None
    return {"supplierType": supplier_type, "country": country, "source": "directory"}
  return None


_SUPPLIER_SOURCE_TYPES = frozenset(
  {"supplier_invoice_registered", "supplier_invoice_paid", "supplier_invoice_cash_payment", "supplier_invoice_privately_paid", "supplier_credit_note"}
)


async def rc_basis_supplier_defaults(session: AsyncSession, company_id: UUID | str, entry_ids: Sequence[UUID | str]) -> dict[str, RcBasisSupplierDefault]:
  """rcBasisSupplierDefaults: where Korrigera starts each verifikat's supplier type, by entry id. A verifikat with no default is
  left out: its picker starts empty. A failed read is the caller's."""
  ids = list(dict.fromkeys(str(entry_id) for entry_id in entry_ids))
  if not ids:
    return {}
  repository = RcBasisSourceRepository(session, company_id)
  entries = await repository.list_entry_sources(ids)
  bank_ids = {e["source_id"] for e in entries if e["source_type"] == "bank_transaction" and e["source_id"]}
  invoice_ids = {e["source_id"] for e in entries if e["source_type"] in _SUPPLIER_SOURCE_TYPES and e["source_id"]}
  bank_by_id = {row["id"]: row for row in await repository.list_bank_texts(bank_ids)} if bank_ids else {}
  card_by_invoice = {row["id"]: row for row in await repository.list_supplier_cards(invoice_ids)} if invoice_ids else {}

  defaults: dict[str, RcBasisSupplierDefault] = {}
  for entry in entries:
    card = card_by_invoice.get(entry["source_id"]) if entry["source_type"] in _SUPPLIER_SOURCE_TYPES else None
    bank = bank_by_id.get(entry["source_id"]) if entry["source_type"] == "bank_transaction" else None
    bank_texts = [bank["merchant_name"], bank["description"], bank["original_description"]] if bank else []
    found = supplier_card_default(card) or directory_supplier_default([*bank_texts, entry["description"]])
    if found:
      defaults[str(entry["id"])] = found
  return defaults
