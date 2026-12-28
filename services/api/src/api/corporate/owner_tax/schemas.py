"""Request bodies shared by the owner tax operations (src/lib/operations/bolaget-owner-tax.ts, which add the path ids) and
the dashboard routes (/bolaget/owner-tax, where the ids are in the path); port of src/lib/bolaget/owner-tax/schemas.ts.

A counterparty is named by party id, or by name (and an org number for a company). A personnummer never travels here: it
is entered in Fortknox, under Aktiebok."""

from typing import Annotated

from pydantic import Field

from api.common.invariants.zod import SaneIsoDateSchema as SaneIsoDate
from api.common.zod import ZBool, ZInt, ZMoney, ZString, gt, gte, lte, max_len, min_len, regex, trim, uuid
from api.corporate.owner_tax.types import LOAN_ACCOUNT_RE, LoanDirection, LoanException, LoanKind, LoanRelation, LoanStatus
from api.corporate.strict import StrictBody
from api.corporate.types import PartyKind

type _Uuid = Annotated[ZString, uuid()]
type _Amount = Annotated[ZMoney, gte(0), lte(1e12)]
type _Note = Annotated[ZString, trim(), max_len(2000)]
# BAS account: 1360-1368 or 1680-1689 (the company lends), 2390-2399 or 2890-2899 (it borrows). Default 1685 or 2893.
type _LoanAccount = Annotated[ZString, regex(LOAN_ACCOUNT_RE)]
# Yearly interest in percent, e.g. 4.5.
type _Rate = Annotated[ZMoney, gte(0), lte(100)]


class K10InputsBody(StrictBody):
  saved_dividend_space: _Amount | None = Field(None, description="Sparat utdelningsutrymme brought forward from your K10 for the year before.")
  cost_basis_override: _Amount | None = Field(None, description="Your omkostnadsbelopp for the shares held at the start of the year; null clears it.")
  payroll_base_override: _Amount | None = Field(
    None,
    description="The löneunderlag when it differs from the payroll here (subsidiaries, state-subsidised pay); null clears it.",
  )
  own_pay_override: _Amount | None = Field(None, description="Your and your närståendes cash pay from the company the year before; null clears it.")
  uses_basic_amount: ZBool | None = Field(None, description="False when you use the grundbelopp in another company this year.")
  note: _Note | None = None


class OwnerLoanCreateBody(StrictBody):
  party_id: _Uuid | None = Field(None, description="The counterparty (from gnubok_get_share_register or the roles).")
  party_name: Annotated[ZString, trim(), min_len(1), max_len(200)] | None = Field(None, description="Or the counterparty's name, when new.")
  party_kind: PartyKind | None = None
  party_org_number: Annotated[ZString, trim(), max_len(20)] | None = Field(
    None,
    description="A company counterparty's org number. Never a personnummer.",
  )
  kind: LoanKind | None = Field(None, description="loan (default), or security the company gave for the party's debt (ABL 21:3).")
  direction: LoanDirection = Field(description="lends: the company lends to the party; borrows: the party lends to the company.")
  relation: LoanRelation | None = Field(
    None,
    description="What the registers cannot tell: group_insider, related_person or controlled_entity (with related_to_party_id). Default none.",
  )
  related_to_party_id: _Uuid | None = Field(None, description="The holder, board member or VD a related person or controlled entity goes through.")
  relation_detail: Annotated[ZString, trim(), max_len(200)] | None = Field(None, description="E.g. make, sambo, barn.")
  account: _LoanAccount | None = None
  principal: Annotated[ZMoney, gt(0), lte(1e12)] = Field(description="The amount lent or secured, SEK.")
  outstanding: _Amount | None = Field(None, description="Still owed; the principal when omitted.")
  interest_rate: _Rate | None = None
  start_date: SaneIsoDate = Field(description="The day the loan was paid out or the security given (YYYY-MM-DD).")
  maturity_date: SaneIsoDate | None = None
  terms: _Note | None = Field(None, description="The main terms: repayment, security, notice.")
  document_id: _Uuid | None = Field(None, description="The loan agreement in the archive.")
  exception: LoanException | None = Field(
    None,
    description="The låneförbud exception the loan is granted under: group_company, business_loan or dispensation.",
  )
  exception_note: _Note | None = Field(None, description="Why the exception applies (e.g. Skatteverket's decision).")
  note: _Note | None = None


class OwnerLoanUpdateBody(StrictBody):
  relation: LoanRelation | None = None
  related_to_party_id: _Uuid | None = None
  relation_detail: Annotated[ZString, trim(), max_len(200)] | None = None
  account: _LoanAccount | None = None
  principal: Annotated[ZMoney, gt(0), lte(1e12)] | None = None
  outstanding: _Amount | None = Field(None, description="Still owed after a repayment.")
  interest_rate: _Rate | None = None
  maturity_date: SaneIsoDate | None = None
  terms: _Note | None = None
  document_id: _Uuid | None = None
  exception: LoanException | None = None
  exception_note: _Note | None = None
  status: LoanStatus | None = Field(None, description="repaid (with repaid_on) or cancelled (registered by mistake).")
  repaid_on: SaneIsoDate | None = None
  note: _Note | None = None


class LoanInterestBody(StrictBody):
  income_year: Annotated[ZInt, gte(2000), lte(2099)]
  interest_amount: _Amount = Field(description="Interest paid (or received) on the loan in the year, SEK.")
  tax_withheld: _Amount | None = Field(None, description="Preliminary tax withheld on interest the company paid (KU20 field 001).")
  note: _Note | None = None
