"""The request contracts of the capital operations (src/lib/operations/bolaget-capital.ts, agent.api.18), ported ahead by
corporate.api.01 for the dashboard's doors (owner values, RULINGS 1; pinned to the TS by tests/parity/corporate). agent
adds the operations themselves and keeps these."""

from typing import Annotated

from pydantic import Field

from api.common.invariants.zod import SaneIsoDateSchema as SaneIsoDate
from api.common.zod import ZBool, ZInt, ZMoney, ZString, gt, gte, lte, max_len, min_len, trim, uuid
from api.corporate.capital.schemas import ContributionCounterAccount
from api.corporate.capital.types import (
  CapitalChangeKind,
  CapitalDecidedBy,
  ContributionKind,
  DividendDecidedBy,
  FondemissionSourceAccount,
  MinskningPurpose,
  RecordDateBasis,
)
from api.corporate.strict import StrictBody
from api.corporate.types import PartyKind

type _Uuid = Annotated[ZString, uuid()]
type _Amount = Annotated[ZMoney, gt(0), lte(1e12)]
type _Name = Annotated[ZString, trim(), min_len(1), max_len(200)]
type _OrgNumber = Annotated[ZString, trim(), max_len(20)]
type _Note = Annotated[ZString, trim(), max_len(2000)]


class DividendCreateIn(StrictBody):
  decided_on: SaneIsoDate = Field(description="The day the bolagsstämma decided the dividend (YYYY-MM-DD).")
  decided_by: DividendDecidedBy = Field(description="arsstamma or extra_stamma: only a stämma decides a dividend (ABL 18:1).")
  decision_id: _Uuid | None = Field(None, description="The stämma decision, when recorded in Fortknox.")
  document_id: _Uuid | None = Field(None, description="The minutes in the archive.")
  amount_per_share: Annotated[ZMoney, gt(0), lte(1e9)] | None = Field(
    None,
    description="Amount per share in SEK (ABL 18:3). Give this or total_amount.",
  )
  total_amount: _Amount | None = Field(None, description="Or the total to split in proportion to the shares.")
  share_class_ids: Annotated[list[_Uuid], max_len(20)] | None = Field(None, description="The classes paid on; all when omitted.")
  record_date_basis: RecordDateBasis | None = Field(
    None,
    description="Which day's aktiebok decides the recipients: decision_date (default), payment_date or other.",
  )
  record_date: SaneIsoDate | None = Field(None, description="With record_date_basis other: that day.")
  payment_date: SaneIsoDate | None = Field(None, description="The betalningsdag the stämma set (ABL 18:3); the decision day when omitted.")
  prudence_confirmed: ZBool | None = Field(None, description="The board assessed the försiktighetsregel (ABL 17:3 second paragraph).")
  note: _Note | None = None


class ShareholderContributionCreateIn(StrictBody):
  kind: ContributionKind | None = Field(None, description="contribution (default) or repayment.")
  party_id: _Uuid | None = Field(None, description="The shareholder (from gnubok_get_share_register).")
  holder_name: _Name | None = Field(None, description="Or the shareholder's name, when new.")
  holder_kind: PartyKind | None = None
  holder_org_number: _OrgNumber | None = Field(None, description="A company shareholder's org number. Never a personnummer.")
  promised_on: SaneIsoDate = Field(description="Contribution: the day it was promised (utfästelse). Repayment: the payment day.")
  amount: _Amount
  conditional: ZBool | None = Field(None, description="Villkorat: may be repaid out of distributable equity.")
  repays_contribution_id: _Uuid | None = Field(None, description="Repayment: the villkorat tillskott repaid.")
  decided_on: SaneIsoDate | None = None
  decided_by: CapitalDecidedBy | None = None
  decision_id: _Uuid | None = None
  document_id: _Uuid | None = Field(None, description="The tillskott agreement in the archive.")
  counter_account: ContributionCounterAccount | None = None
  note: _Note | None = None


class CapitalChangeAllotmentIn(StrictBody):
  party_id: _Uuid | None = None
  name: _Name | None = None
  kind: PartyKind | None = None
  org_number: _OrgNumber | None = None
  share_count: Annotated[ZInt, gte(1)]


class CapitalChangeCreateIn(StrictBody):
  kind: CapitalChangeKind
  decided_on: SaneIsoDate
  decided_by: CapitalDecidedBy
  decision_id: _Uuid | None = None
  document_id: _Uuid | None = None
  share_class_id: _Uuid | None = Field(None, description="The class; optional with one class.")
  share_count: Annotated[ZInt, gte(0), lte(1_000_000_000)] = Field(
    description="New shares (emission) or cancelled shares (minskning); 0 when only the kvotvärde changes.",
  )
  share_capital_amount: _Amount | None = Field(None, description="The change of aktiekapital; kvotvärde x share_count when omitted.")
  price_per_share: Annotated[ZMoney, gt(0), lte(1e9)] | None = Field(None, description="Nyemission: the subscription price per share.")
  subscription_start: SaneIsoDate | None = None
  subscription_end: SaneIsoDate | None = None
  source_account: FondemissionSourceAccount | None = Field(None, description="Fondemission: the fund (ABL 12:1); 2091 when omitted.")
  purpose: MinskningPurpose | None = Field(None, description="Minskning: forlusttackning, aterbetalning or fri_fond (ABL 20:1).")
  allotments: Annotated[list[CapitalChangeAllotmentIn], max_len(200)] | None = Field(
    None,
    description="Nyemission: who was allotted how many shares.",
  )
  allotted_on: SaneIsoDate | None = Field(None, description="The allotment day; the decision day when omitted.")
  note: _Note | None = None
