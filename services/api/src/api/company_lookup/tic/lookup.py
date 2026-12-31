"""Org number and name lookups in TIC's register (src/extensions/general/tic/lib/lookup.ts), ported by company_lookup.api.02 part 2.

The results are the wire's: CompanyLookupResult and CompanySearchHit of src/lib/company-lookup/types.ts."""

from typing import Any

from api.common.port_stub import PortStub


async def lookup_company_by_org_number(org_number: str, *, purpose: str | None = None, subject: str | None = None) -> dict[str, Any] | None:
  """The company as a CompanyLookupResult, or None when no company has the number. Raises TICAPIError."""
  raise PortStub("src/extensions/general/tic/lib/lookup.ts:lookupCompanyByOrgNumber")


async def lookup_company_outcome(org_number: str, charge: dict[str, Any] | None = None) -> dict[str, Any]:
  """The lookup as core asks for it (LOOKUP_COMPANY_SERVICE): a RegistryLookupOutcome, the register's own failures included."""
  raise PortStub("src/extensions/general/tic/lib/lookup.ts:lookupCompanyOutcome")


async def search_companies_for_lookup(query: str, *, purpose: str | None = None, subject: str | None = None) -> list[dict[str, Any]]:
  """Free-text name search: up to five CompanySearchHits, active companies first. Raises TICAPIError."""
  raise PortStub("src/extensions/general/tic/lib/lookup.ts:searchCompaniesForLookup")
