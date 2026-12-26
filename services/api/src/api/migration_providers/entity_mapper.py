"""Provider DTOs mapped to our rows (port of src/extensions/general/arcim-migration/lib/entity-mapper.ts, started early
by import_export.api.02 with the company card /preview shows; the registers are import_export.api.03's)."""

import re
from typing import Any


def map_company_info(dto: dict[str, Any]) -> dict[str, Any]:
  """mapCompanyInfo: a CompanyInformationDto (under its TS keys) as company settings values."""
  address = dto.get("address") or {}
  contact = dto.get("contact") or {}
  # "MM-DD"; parseInt reads the leading digits.
  month = re.match(r"\s*\+?(\d+)", (dto.get("fiscalYearStart") or "").split("-")[0], re.ASCII)
  start_month = int(month[1]) if month and 1 <= int(month[1]) <= 12 else 1
  return {
    "company_name": dto.get("companyName") or None,
    "org_number": dto.get("organizationNumber") or None,
    "vat_number": dto.get("vatNumber") or None,
    "fiscal_year_start_month": start_month,
    "address_line1": " ".join(part for part in (address.get("streetName"), address.get("buildingNumber")) if part) or None,
    "postal_code": address.get("postalZone") or None,
    "city": address.get("cityName") or None,
    "phone": contact.get("telephone") or None,
    "email": contact.get("email") or None,
  }
