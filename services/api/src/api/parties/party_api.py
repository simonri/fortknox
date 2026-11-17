"""Parties: the party behind a supplier or customer, as the v1 REST API and the MCP server hand it to an agent (port of
src/lib/parties/party-api.ts).

One shape for both surfaces: identity, where the party sits (roles, status), the register's summary and what the
ledger has seen. Read-only; the write paths (promote, enrich, merge) stay in the app until the parties resource lands
in v1.

`party_for_api` returns the TS's JSON object (snake_case keys, as the TS wrote them). `PartyForApi` is the pydantic
counterpart of the TS's `PartyForApiSchema`, for the OpenAPI spec and the agent skill; `z.number()` is `int | float`
so a whole number serializes as the TS wrote it.
"""

from collections.abc import Mapping
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from api.parties.register import get_dossier
from api.parties.registry_summary import registry_summary

type PartyForApiDict = dict[str, Any]


def party_for_api(dossier: Mapping[str, Any]) -> PartyForApiDict:
  p = dossier["party"]
  s = p.get("stats")
  return {
    "id": p["id"],
    "display_name": p["displayName"],
    "legal_name": p["legalName"],
    "org_number": p["orgNumber"],
    "vat_number": p["vatNumber"],
    "country": p["country"],
    "kind": p["kind"],
    "status": p["status"],
    "roles": {"supplier_id": p["roles"]["supplierId"], "customer_id": p["roles"]["customerId"]},
    "registry": registry_summary(dossier["facts"]),
    "ledger": {
      "occurrences": s["occurrences"],
      "expense_sek": s["expenseSek"],
      "revenue_sek": s["revenueSek"],
      "first_seen": s["firstSeen"],
      "last_seen": s["lastSeen"],
      # `s.dominantAccount ?? null`
      "dominant_account": s.get("dominantAccount"),
    }
    if s
    else None,
    "identities": [{"scheme": i["scheme"], "value": i["value"], "status": i["status"], "seen_count": i["seenCount"]} for i in dossier["identities"]],
  }


async def expand_party(session: AsyncSession, company_id: UUID | str, party_id: str | None) -> PartyForApiDict | None:
  """The party behind a row, for ?expand=party: None when the row has none or it was dismissed."""
  if not party_id:
    return None
  dossier = await get_dossier(session, company_id, party_id)
  return party_for_api(dossier) if dossier else None


# ── The v1 REST schema (PartyForApiSchema) ──────────────────────────────────


class RegistryStatus(BaseModel):
  label: str
  active: bool


class RegistryRegistrations(BaseModel):
  f_tax: bool | None
  vat: bool | None
  employer: bool | None


class RegistryIndustry(BaseModel):
  code: str
  label: str


class RegistryTurnover(BaseModel):
  band: str
  year: str | None


class RegistryAddress(BaseModel):
  co: str | None
  street: str | None
  postal_code: str | None
  city: str | None


class RegistryContact(BaseModel):
  email: str | None
  phone: str | None
  address: RegistryAddress | None


class PartyRegistry(BaseModel):
  legal_name: str | None
  legal_form: str | None
  status: RegistryStatus | None
  warning: str | None
  registrations: RegistryRegistrations
  industry: RegistryIndustry | None
  seat: str | None
  registered_at: str | None
  active_since: str | None
  active_until: str | None
  employees_band: str | None
  turnover: RegistryTurnover | None
  workplaces: int | float | None
  contact: RegistryContact
  vat_number: str | None
  fetched_at: str | None


class PartyLedger(BaseModel):
  occurrences: int | float
  expense_sek: int | float
  revenue_sek: int | float
  first_seen: str | None
  last_seen: str | None
  dominant_account: str | None


class PartyRoles(BaseModel):
  supplier_id: UUID | None
  customer_id: UUID | None


class PartyIdentity(BaseModel):
  scheme: str
  value: str
  status: str
  seen_count: int | float


class PartyForApi(BaseModel):
  id: UUID
  display_name: str
  legal_name: str | None
  org_number: str | None
  vat_number: str | None
  country: str | None
  """ISO 3166-1 alpha-2 read out of vouchers or a register; None when unknown."""
  kind: str
  status: Literal["confirmed", "suggested"]
  roles: PartyRoles
  registry: PartyRegistry | None
  """What SCB's company register says, or None when it was never asked."""
  ledger: PartyLedger | None
  """What the ledger has seen under this party's keys in the dossier's period."""
  identities: list[PartyIdentity]
  """Payment identities seen on documents: bankgiro, plusgiro."""
