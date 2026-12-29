"""The request contracts of commitments and holdings (port of src/lib/commitments/schemas.ts), shared by every door (the
dashboard's session routes, v1 and MCP through src/lib/operations/commitments.ts). Strict: an unknown field is refused,
never dropped."""

from typing import Annotated

from pydantic import Field

from api.closing.group_holding_account import is_group_holding_account
from api.common.invariants.zod import SaneIsoDateSchema as SaneIsoDate
from api.common.zod import OMIT, RefineCtx, ZBool, ZInt, ZMoney, ZString, gte, lte, max_len, min_len, refine, regex, trim, uuid, zod_refine
from api.corporate.commitments.types import AgreementPeriod, GroupRelation, ManualAgreementKind, SecurityKind
from api.corporate.strict import StrictBody

type _Uuid = Annotated[ZString, uuid()]
type _Money = Annotated[ZMoney, gte(0), lte(10_000_000_000)]
type _Percent = Annotated[ZMoney, gte(0), lte(100)]


class _Validity(StrictBody):
  @zod_refine
  def _valid_to_after_valid_from(self) -> "_Validity":
    ctx = RefineCtx()
    valid_from, valid_to = getattr(self, "valid_from", None), getattr(self, "valid_to", None)
    if valid_from and valid_to and valid_to < valid_from:
      ctx.add("Slutdatumet ligger före startdatumet.", ["valid_to"])
    ctx.done()
    return self


class UpdateAgreementBody(StrictBody):
  kind: ManualAgreementKind = OMIT
  title: Annotated[ZString, trim(), min_len(1), max_len(200)] = Field(
    OMIT,
    description="What the agreement is, as the company calls it (e.g. Hyresavtal kontor Vasagatan).",
  )
  counterparty_name: Annotated[ZString, trim(), max_len(200)] | None = Field(None, description="The other party as named in the agreement.")
  counterparty_party_id: _Uuid | None = Field(None, description="The counterparty in the company's parties (party_id), when known.")
  starts_on: SaneIsoDate | None = Field(None, description="yyyy-MM-dd the agreement starts.")
  ends_on: SaneIsoDate | None = Field(None, description="yyyy-MM-dd it ends or expires (bindningstid, maturity, expiry of a permit or domain).")
  notice_months: Annotated[ZInt, gte(0), lte(120)] | None = Field(
    None,
    description="Uppsägningstid in months before ends_on; gives a notice date in Viktiga datum.",
  )
  renewal_terms: Annotated[ZString, trim(), max_len(500)] | None = Field(
    None,
    description="How it renews when not terminated, e.g. Förlängs 12 månader i taget.",
  )
  amount: _Money | None = Field(None, description="The recurring payment (or the one payment), SEK unless currency says otherwise.")
  currency: Annotated[ZString, trim(), regex(r"^[A-Z]{3}$")] = Field(OMIT, description="ISO 4217, default SEK.")
  period: AgreementPeriod | None = Field(None, description="How often amount falls due.")
  first_due_on: SaneIsoDate | None = Field(None, description="yyyy-MM-dd of the first payment when it is not starts_on; later ones follow by period.")
  principal: _Money | None = Field(None, description="A loan: the amount borrowed.")
  interest_rate: Annotated[ZMoney, gte(0), lte(100)] | None = Field(None, description="A loan: the annual interest rate in percent.")
  document_id: _Uuid | None = Field(None, description="The archived document the agreement is in (document_id). Linked, never read into fields.")
  notes: Annotated[ZString, trim(), max_len(4000)] | None = None

  @zod_refine
  def _agreement_dates(self) -> "UpdateAgreementBody":
    ctx = RefineCtx()
    if self.starts_on and self.ends_on and self.ends_on < self.starts_on:
      ctx.add("Slutdatumet ligger före startdatumet.", ["ends_on"])
    if self.amount is not None and self.amount > 0 and self.period is None:
      ctx.add("Ange hur ofta beloppet ska betalas.", ["period"])
    if self.first_due_on and self.ends_on and self.first_due_on > self.ends_on:
      ctx.add("Första betalningen ligger efter slutdatumet.", ["first_due_on"])
    ctx.done()
    return self


class CreateAgreementBody(UpdateAgreementBody):
  kind: ManualAgreementKind = Field(
    description="rental, lease, loan, subscription, insurance, employment, shareholder, investment, customer, permit, ip_right, domain, guarantee "
    + "or other.",
  )
  title: Annotated[ZString, trim(), min_len(1), max_len(200)] = Field(
    description="What the agreement is, as the company calls it (e.g. Hyresavtal kontor Vasagatan).",
  )


class EndAgreementBody(StrictBody):
  ended_on: SaneIsoDate = Field(OMIT, description="yyyy-MM-dd the agreement ended; default today. An earlier ends_on stays.")


class UpdateSecurityBody(_Validity):
  kind: SecurityKind = OMIT
  description: Annotated[ZString, trim(), min_len(1), max_len(300)] = Field(
    OMIT,
    description="What is pledged or promised, e.g. Företagsinteckning i Handelsbanken för checkkredit.",
  )
  amount: _Money = Field(
    OMIT,
    description="SEK: the mortgage amount (pantbrev, företagsinteckning), the book value of the pledged asset or the amount of the guarantee.",
  )
  in_favour_of_name: Annotated[ZString, trim(), max_len(200)] | None = Field(None, description="Who the security or guarantee is given to.")
  in_favour_of_party_id: _Uuid | None = Field(None, description="That party in the company's parties (party_id), when known.")
  for_group_company: ZBool = Field(OMIT, description="Given for or to a group company (ÅRL 5 kap. 16 §): stated apart in the note.")
  agreement_id: _Uuid | None = Field(None, description="The loan agreement the security is for (agreement_id).")
  valid_from: SaneIsoDate | None = Field(None, description="yyyy-MM-dd it was given.")
  valid_to: SaneIsoDate | None = Field(None, description="yyyy-MM-dd it was released; open while it holds.")
  document_id: _Uuid | None = Field(None, description="The archived document (pantförskrivning, borgensförbindelse).")
  notes: Annotated[ZString, trim(), max_len(4000)] | None = None


class CreateSecurityBody(UpdateSecurityBody):
  kind: SecurityKind = Field(
    description="Ställd säkerhet: foretagsinteckning, fastighetsinteckning, aganderattsforbehall, belanad_fordran, other_security. "
    + "Eventualförpliktelse: borgen, other_contingency.",
  )
  description: Annotated[ZString, trim(), min_len(1), max_len(300)] = Field(
    description="What is pledged or promised, e.g. Företagsinteckning i Handelsbanken för checkkredit.",
  )
  amount: _Money = Field(
    description="SEK: the mortgage amount (pantbrev, företagsinteckning), the book value of the pledged asset or the amount of the guarantee.",
  )


class UpdateGroupLinkBody(_Validity):
  relation: GroupRelation = OMIT
  counterparty_name: Annotated[ZString, trim(), min_len(1), max_len(200)] = Field(OMIT, description="The other company's name.")
  counterparty_org_number: Annotated[ZString, trim(), max_len(40)] | None = Field(
    None,
    description="Its organisation number (a foreign one as registered there).",
  )
  counterparty_registered_office: Annotated[ZString, trim(), max_len(120)] | None = Field(
    None,
    description="Its säte, for the koncernförhållanden note.",
  )
  party_id: _Uuid | None = Field(None, description="The company in the parties register (party_id), when known.")
  ownership_percent: _Percent | None = Field(None, description="Share of the capital held, percent.")
  voting_percent: _Percent | None = Field(None, description="Share of the votes held, percent.")
  valid_from: SaneIsoDate | None = Field(None, description="yyyy-MM-dd the relation began.")
  valid_to: SaneIsoDate | None = Field(None, description="yyyy-MM-dd it ended; open while it holds.")
  bas_account: Annotated[ZString, trim(), refine(is_group_holding_account, "Ett konto i 13xx")] | None = Field(
    None, description="The 13xx account (finansiella anläggningstillgångar) the holding or claim is booked on, as a string."
  )
  linked_company_id: _Uuid | None = Field(None, description="The same company in Fortknox, when it is in the caller's team.")
  notes: Annotated[ZString, trim(), max_len(4000)] | None = None


class CreateGroupLinkBody(UpdateGroupLinkBody):
  relation: GroupRelation = Field(description="parent (holds this company), subsidiary (dotterföretag) or associate (intresseföretag).")
  counterparty_name: Annotated[ZString, trim(), min_len(1), max_len(200)] = Field(description="The other company's name.")
