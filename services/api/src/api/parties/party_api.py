"""Parties: the party behind a supplier or customer, as the v1 REST API and the MCP server hand it to an agent (port of
src/lib/parties/party-api.ts).

One shape for both surfaces: identity, where the party sits (roles, status), the register's summary and what the
ledger has seen. Read-only; the write paths (promote, enrich, merge) stay in the app until the parties resource lands
in v1.

`party_for_api` returns the TS's JSON object (snake_case keys, as the TS wrote them). `PartyForApi` is the ZodModel
port of the TS's `PartyForApiSchema` (PLAN 4.9), for the OpenAPI spec and the agent skill: strict like Zod (no string
numbers, `z.string().uuid()` kept as the string it was), `z.number()` as ZNumber (`{type: number}` in the JSON schema)
and the two amounts as ZMoney (Decimal in the parsed object, a number on the wire).
"""

from collections.abc import Mapping
from typing import Annotated, Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.zod import ZBool, ZMoney, ZNumber, ZodModel, ZString, uuid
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


type _Uuid = Annotated[ZString, uuid()]


class RegistryStatus(ZodModel):
  label: ZString
  active: ZBool


class RegistryRegistrations(ZodModel):
  f_tax: ZBool | None
  vat: ZBool | None
  employer: ZBool | None


class RegistryIndustry(ZodModel):
  code: ZString
  label: ZString


class RegistryTurnover(ZodModel):
  band: ZString
  year: ZString | None


class RegistryAddress(ZodModel):
  co: ZString | None
  street: ZString | None
  postal_code: ZString | None
  city: ZString | None


class RegistryContact(ZodModel):
  email: ZString | None
  phone: ZString | None
  address: RegistryAddress | None


class PartyRegistry(ZodModel):
  legal_name: ZString | None
  legal_form: ZString | None
  status: RegistryStatus | None
  warning: ZString | None
  registrations: RegistryRegistrations
  industry: RegistryIndustry | None
  seat: ZString | None
  registered_at: ZString | None
  active_since: ZString | None
  active_until: ZString | None
  employees_band: ZString | None
  turnover: RegistryTurnover | None
  workplaces: ZNumber | None
  contact: RegistryContact
  vat_number: ZString | None
  fetched_at: ZString | None


class PartyLedger(ZodModel):
  occurrences: ZNumber
  expense_sek: ZMoney
  revenue_sek: ZMoney
  first_seen: ZString | None
  last_seen: ZString | None
  dominant_account: ZString | None


class PartyRoles(ZodModel):
  supplier_id: _Uuid | None
  customer_id: _Uuid | None


class PartyIdentity(ZodModel):
  scheme: ZString
  value: ZString
  status: ZString
  seen_count: ZNumber


class PartyForApi(ZodModel):
  id: _Uuid
  display_name: ZString
  legal_name: ZString | None
  org_number: ZString | None
  vat_number: ZString | None
  country: ZString | None
  """ISO 3166-1 alpha-2 read out of vouchers or a register; None when unknown."""
  kind: ZString
  status: Literal["confirmed", "suggested"]
  roles: PartyRoles
  registry: PartyRegistry | None
  """What SCB's company register says, or None when it was never asked."""
  ledger: PartyLedger | None
  """What the ledger has seen under this party's keys in the dossier's period."""
  identities: list[PartyIdentity]
  """Payment identities seen on documents: bankgiro, plusgiro."""
