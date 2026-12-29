"""Request bodies of the capital events (port of src/lib/bolaget/capital/schemas.ts), shared by the capital operations
(api.agent.bolaget_capital_inputs, which add the path ids) and the dashboard routes (/bolaget/capital, where the id is in
the path), plus the bodies of the app-only steps: the "who received" step for a dividend already in the ledger, and the
KU31 answers per year."""

from typing import Annotated, Literal

from pydantic import Field

from api.common.invariants.zod import SaneIsoDateSchema as SaneIsoDate
from api.common.zod import ZBool, ZInt, ZMoney, ZString, gt, gte, lte, max_len, min_len, regex, trim, uuid
from api.corporate.capital.types import DividendDecidedBy, DividendSourceAccount
from api.corporate.strict import StrictBody
from api.corporate.types import PartyKind

type _Uuid = Annotated[ZString, uuid()]
type _Name = Annotated[ZString, trim(), min_len(1), max_len(200)]
type _OrgNumber = Annotated[ZString, trim(), max_len(20)]
# Bank account (BAS 19xx). Default: the company's primary bank account.
type _BankAccount = Annotated[ZString, regex(r"^19\d\d$")]
# The account a tillskott is booked against: a bank account (19xx, the primary one by default), or 1685 while only promised.
type ContributionCounterAccount = Annotated[ZString, regex(r"^(19\d\d|1685)$")]


class DividendBookBody(StrictBody):
  source_account: DividendSourceAccount | None = Field(None, description="2098 or 2091; chosen from the balance on the decision day when omitted.")
  prudence_confirmed: ZBool | None = Field(None, description="Confirms the försiktighetsregel assessment (ABL 17:3) now.")


class DividendPayBody(StrictBody):
  paid_on: SaneIsoDate | None = Field(None, description="The day the money left; the betalningsdag when omitted.")
  bank_account: _BankAccount | None = None
  journal_entry_id: _Uuid | None = Field(None, description="A payout verifikat already posted (D 2898 / K bank) to link instead of booking.")


class CapitalChangeBookBody(StrictBody):
  step: Literal["payment", "registration"]
  date: SaneIsoDate = Field(description="The payment day or the registration day.")
  bank_account: _BankAccount | None = None


class LedgerDividendRecipient(StrictBody):
  party_id: _Uuid | None = None
  name: _Name | None = None
  kind: PartyKind | None = None
  org_number: _OrgNumber | None = None
  amount: Annotated[ZMoney, gt(0), lte(1e12)]
  share_count: Annotated[ZInt, gte(0)] | None = None


class LedgerDividendBody(StrictBody):
  decided_on: SaneIsoDate
  decided_by: DividendDecidedBy
  paid_on: SaneIsoDate
  payout_entry_id: _Uuid
  decision_entry_id: _Uuid | None = None
  recipients: Annotated[list[LedgerDividendRecipient], min_len(1), max_len(200)]
  note: Annotated[ZString, trim(), max_len(2000)] | None = None


class Ku31SettingsBody(StrictBody):
  famansforetag: ZBool | None = None
  contact_name: Annotated[ZString, trim(), max_len(50)] | None = None
  contact_phone: Annotated[ZString, trim(), max_len(20)] | None = None
  contact_email: Annotated[ZString, trim(), max_len(254)] | None = None
