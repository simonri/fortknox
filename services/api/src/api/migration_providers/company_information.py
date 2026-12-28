"""The company a provider connection opens, as a CompanyInformationDto under its TS keys (port of fetchCompanyInfoDirect of
src/lib/providers/provider-data-fetcher.ts and of map*ToCompanyInformation of the six <provider>/mapper.ts, ported early by
import_export.api.04: the OAuth exchange compares its org number). A key the provider did not send is left out."""

from collections.abc import Mapping
from typing import Any, Final

from api.migration_providers.bjornlunden_client import BjornLundenClient
from api.migration_providers.bokio_client import BokioClient
from api.migration_providers.briox_client import BrioxClient
from api.migration_providers.fortnox_client import FortnoxClient
from api.migration_providers.visma_client import VismaClient
from api.migration_providers.wint_client import WintClient

type Raw = Mapping[str, Any]
type Dto = dict[str, Any]

_fortnox_client: Final = FortnoxClient()
_visma_client: Final = VismaClient()
_briox_client: Final = BrioxClient()
_bokio_client: Final = BokioClient()
_bjorn_lunden_client: Final = BjornLundenClient()
_wint_client: Final = WintClient()


def _pick(raw: Raw, **sources: str) -> Dto:
  return {key: raw[source] for key, source in sources.items() if source in raw}


def _company(raw: Raw, name: Any, number: Dto, **rest: Any) -> Dto:
  """`number` is the org number under `organizationNumber`, or empty when the provider sent none."""
  name = "" if name is None else name
  legal_entity = {"registrationName": name, **_pick(number, companyId="organizationNumber"), "companyIdSchemeId": "SE:ORGNR"}
  return {"companyName": name, **number, "legalEntity": legal_entity, **rest, "_raw": raw}


def map_fortnox_to_company_information(raw: Raw) -> Dto:
  return _company(
    raw,
    raw.get("CompanyName"),
    _pick(raw, organizationNumber="OrganizationNumber"),
    address=_pick(raw, streetName="Address", cityName="City", postalZone="ZipCode", countryCode="Country"),
    contact=_pick(raw, email="Email", telephone="Phone1", website="WWW"),
  )


def map_visma_to_company_information(raw: Raw) -> Dto:
  return _company(
    raw,
    raw.get("Name"),
    _pick(raw, organizationNumber="CorporateIdentityNumber"),
    address=_pick(raw, streetName="Address1", cityName="City", postalZone="PostalCode", countryCode="CountryCode"),
    contact=_pick(raw, email="Email", telephone="Phone"),
    **_pick(raw, baseCurrency="CurrencyCode"),
  )


def _first_of(*choices: tuple[Raw, str]) -> Any:
  """`a[x] ?? b[y]`."""
  return next((source[key] for source, key in choices if source.get(key) is not None), None)


def map_briox_to_company_information(raw: Raw) -> Dto:
  """/user/info answers `{info: {company_name, accounts: [...]}}`."""
  info = raw.get("info")
  info = raw if info is None else info
  account = next(iter(info.get("accounts") or []), None) or {}
  address = account.get("address") or {}
  country, email, phone = (
    _first_of((address, "countrycode"), (address, "country")),
    _first_of((account, "email"), (info, "email")),
    _first_of((account, "phone"), (info, "phone")),
  )
  return _company(
    raw,
    _first_of((info, "company_name"), (account, "database_label")),
    _pick(account, organizationNumber="organization_number"),
    address=_pick(address, streetName="addressline1", additionalStreetName="addressline2", cityName="city", postalZone="zip")
    | ({} if country is None else {"countryCode": country}),
    contact=({} if email is None else {"email": email}) | ({} if phone is None else {"telephone": phone}) | _pick(account, website="website"),
  )


def map_bokio_to_company_information(raw: Raw) -> Dto:
  address = raw.get("address")
  parts = {"streetName": "line1", "additionalStreetName": "line2", "cityName": "city", "postalZone": "postalCode", "countryCode": "country"}
  return _company(
    raw,
    raw.get("name"),
    _pick(raw, organizationNumber="organizationNumber"),
    **({"address": _pick(address, **parts)} if address else {}),
    **_pick(raw, vatNumber="vatNumber", baseCurrency="currency"),
  )


def map_bjorn_lunden_to_company_information(raw: Raw) -> Dto:
  currency = (raw.get("preferredSettings") or {}).get("currency")
  return _company(
    raw,
    raw.get("name"),
    _pick(raw, organizationNumber="orgNumber"),
    address=_pick(raw, streetName="street", additionalStreetName="box", postalZone="zip", cityName="city", countryCode="country"),
    contact=_pick(raw, telephone="phone", email="email"),
    **_pick(raw, vatNumber="vatNumber"),
    baseCurrency="SEK" if currency is None else currency,
  )


def map_wint_to_company_information(raw: Raw) -> Dto:
  first_year = next(iter(raw.get("FinancialYears") or []), None) or {}
  start = first_year.get("Start")
  return _company(
    raw,
    raw.get("Name"),
    {"organizationNumber": raw["Org"]} if raw.get("Org") else {},
    **({"contact": {"website": raw["Url"]}} if raw.get("Url") else {}),
    **({"fiscalYearStart": start[:10]} if isinstance(start, str) and start else {}),
    baseCurrency="SEK",
  )


async def fetch_company_info_direct(provider: str, access_token: str, provider_company_id: str | None = None) -> Dto | None:
  """None means there is nothing to fetch (an unknown provider, or no provider company id where one is needed), never that
  the call failed: a failure raises."""
  if provider == "fortnox":
    data = (await _fortnox_client.get(access_token, "/companyinformation")).get("CompanyInformation")
    return map_fortnox_to_company_information(data) if data else None
  if provider == "visma":
    return map_visma_to_company_information(await _visma_client.get(access_token, "/companysettings"))
  if provider == "briox":
    return map_briox_to_company_information(await _briox_client.get(access_token, "/user/info"))
  if provider == "bokio":
    company = await _bokio_client.get_company(access_token, provider_company_id) if provider_company_id else None
    return map_bokio_to_company_information(company) if company else None
  if provider == "bjornlunden":
    if not provider_company_id:
      return None
    return map_bjorn_lunden_to_company_information(await _bjorn_lunden_client.get(access_token, provider_company_id, "/details"))
  if provider == "wint":
    # The token is company-scoped: /api/Auth describes the company it opens.
    return map_wint_to_company_information(await _wint_client.get(access_token, "/api/Auth"))
  return None
