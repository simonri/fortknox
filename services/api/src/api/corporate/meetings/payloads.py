"""The terms of each kind of decision, validated before a decision is stored (corporate_decisions.payload; port of
src/lib/bolaget/meetings/payloads.ts). One schema per kind; strict, so nothing else (a personnummer among it) rides along. Names and
party ids only.

The capital kinds (utdelning, nyemission, fondemission, minskning, optioner, återbetalning av villkorat tillskott) are stored here and
booked by the capital operations, which read them through the meeting store's load_decision."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Annotated, Any, Final, Literal

from pydantic import Field

from api.common.invariants.zod import SaneIsoDateSchema as SaneIsoDate
from api.common.zod import ZBool, ZInt, ZMoney, ZString, gte, lte, max_len, min_len, safe_parse, trim, uuid, zod_output
from api.corporate.meetings.types import DecisionKind
from api.corporate.strict import StrictBody
from api.corporate.types import CompanyRoleKind, PartyKind

type BoardElectionRole = Literal["styrelseledamot", "styrelseordforande", "styrelsesuppleant"]
type AuditorElectionRole = Literal["revisor", "huvudansvarig_revisor", "revisorssuppleant"]
BOARD_ELECTION_ROLES: Final[tuple[CompanyRoleKind, ...]] = ("styrelseledamot", "styrelseordforande", "styrelsesuppleant")
AUDITOR_ELECTION_ROLES: Final[tuple[CompanyRoleKind, ...]] = ("revisor", "huvudansvarig_revisor", "revisorssuppleant")

type _Uuid = Annotated[ZString, uuid()]
type _Money = Annotated[ZMoney, gte(0), lte(1e13)]
type _SignedMoney = Annotated[ZMoney, gte(-1e13), lte(1e13)]
type _Count = Annotated[ZInt, gte(1), lte(1_000_000_000)]
type _Name = Annotated[ZString, trim(), min_len(1), max_len(200)]
# A company's org number (a revisionsbolag). Never a personnummer: the service refuses one.
type _Org = Annotated[ZString, trim(), max_len(20)]
type _ShareClassCode = Annotated[ZString, trim(), max_len(12)]
type _Term = Annotated[ZString, trim(), max_len(200)]


class _PartyRef(StrictBody):
  """A person or company the decision names: an existing party, or a name."""

  party_id: _Uuid | None = None
  name: _Name


class DischargedPerson(_PartyRef):
  roles: Annotated[list[CompanyRoleKind], max_len(6)] = Field(default_factory=list)
  granted: ZBool = True


class ElectedMember(_PartyRef):
  role: BoardElectionRole


class ElectedAuditor(_PartyRef):
  kind: PartyKind = "person"
  org_number: _Org | None = None
  role: AuditorElectionRole


class PartyAmount(_PartyRef):
  amount: _Money


class Subscriber(_PartyRef):
  share_count: _Count


class AccountsAdoptionPayload(StrictBody):
  """ABL 7:11 p. 1: the stämma adopts the resultaträkning and balansräkning."""

  fiscal_period_id: _Uuid | None = None
  annual_report_version_id: _Uuid | None = None


class DispositionPayload(StrictBody):
  """ABL 7:11 p. 2: the disposition of the profit or loss in the adopted balansräkning."""

  fiscal_period_id: _Uuid | None = None
  # The stämma followed the board's proposal (ÅRL 6:2).
  follows_board_proposal: ZBool = True
  # Fritt eget kapital at the stämma's disposal.
  available_amount: _SignedMoney | None = None
  dividend_total: _Money | None = None
  carried_forward: _SignedMoney | None = None
  board_proposal_text: Annotated[ZString, trim(), max_len(4000)] | None = None


class DividendPayload(StrictBody):
  """ABL 18:3: the amount per share and, outside an avstämningsbolag, the betalningsdag."""

  amount_per_share: _Money
  share_count: _Count
  total_amount: _Money
  payment_date: SaneIsoDate | None = None
  share_class_code: _ShareClassCode | None = None
  fiscal_period_id: _Uuid | None = None


class DischargePayload(StrictBody):
  """ABL 7:11 p. 3: discharge for each board member and the VD."""

  fiscal_period_id: _Uuid | None = None
  persons: Annotated[list[DischargedPerson], max_len(50)]


class BoardElectionPayload(StrictBody):
  """ABL 8:8: the stämma elects the board (and suppleanter)."""

  members: Annotated[list[ElectedMember], max_len(30)]
  # e.g. "intill slutet av nästa årsstämma" (ABL 8:13).
  term: _Term | None = None


class AuditorElectionPayload(StrictBody):
  """ABL 9:8: the stämma elects the revisor."""

  auditors: Annotated[list[ElectedAuditor], max_len(10)]
  term: _Term | None = None
  # The bolagsordning has no revisor (ABL 9:1 second para).
  no_auditor: ZBool = False


class FeesPayload(StrictBody):
  board_fees: Annotated[list[PartyAmount], max_len(30)] = Field(default_factory=list)
  board_fee_total: _Money | None = None
  auditor_fee: Annotated[ZString, trim(), max_len(500)] | None = None


class ArticlesPayload(StrictBody):
  """ABL 3:4-5: decided by the stämma, filed with Bolagsverket at once."""

  sections: Annotated[ZString, trim(), max_len(500)] | None = None
  new_wording: Annotated[ZString, trim(), max_len(8000)] | None = None


class NewIssuePayload(StrictBody):
  """ABL 13 kap."""

  share_count: _Count
  price_per_share: _Money
  share_class_code: _ShareClassCode | None = None
  subscription_end: SaneIsoDate | None = None
  payment_date: SaneIsoDate | None = None
  subscribers: Annotated[list[Subscriber], max_len(100)] = Field(default_factory=list)


class BonusIssuePayload(StrictBody):
  """ABL 12 kap."""

  amount: _Money
  new_share_count: _Count | None = None
  source: Annotated[ZString, trim(), max_len(200)] | None = None


class ReductionPayload(StrictBody):
  """ABL 20 kap."""

  amount: _Money
  purpose: Literal["tackning_forlust", "aterbetalning", "fri_fond"] | None = None
  cancelled_share_count: _Count | None = None


class OptionsPayload(StrictBody):
  """ABL 14 kap."""

  option_count: _Count
  strike_price: _Money
  subscription_end: SaneIsoDate | None = None
  exercise_end: SaneIsoDate | None = None


class ContributionRepaymentPayload(StrictBody):
  """K2 15.6: repayment of a villkorat tillskott needs a stämma decision."""

  total_amount: _Money
  recipients: Annotated[list[PartyAmount], max_len(50)] = Field(default_factory=list)
  payment_date: SaneIsoDate | None = None


class OtherPayload(StrictBody):
  """A procedural item (öppnande, val av ordförande, ...) or anything else."""

  topic: Annotated[ZString, trim(), max_len(60)] | None = None


DECISION_PAYLOAD_SCHEMAS: Final[Mapping[DecisionKind, type[StrictBody]]] = {
  "faststallande_rr_br": AccountsAdoptionPayload,
  "resultatdisposition": DispositionPayload,
  "utdelning": DividendPayload,
  "ansvarsfrihet": DischargePayload,
  "val_styrelse": BoardElectionPayload,
  "val_revisor": AuditorElectionPayload,
  "arvoden": FeesPayload,
  "andrad_bolagsordning": ArticlesPayload,
  "nyemission": NewIssuePayload,
  "fondemission": BonusIssuePayload,
  "minskning": ReductionPayload,
  "optioner": OptionsPayload,
  "aterbetalning_villkorat_tillskott": ContributionRepaymentPayload,
  "ovrigt": OtherPayload,
}


@dataclass(frozen=True, slots=True)
class PayloadCheck:
  """`ok` with the validated terms, or the `issues` ({field, message}) that refuse them."""

  ok: bool
  payload: dict[str, Any] = field(default_factory=dict)
  issues: list[dict[str, str]] = field(default_factory=list)


def parse_decision_payload(kind: DecisionKind, payload: Any) -> PayloadCheck:
  """The payload of a kind, validated; defaults filled in, amounts as Decimal. A nullish field not sent is left out."""
  parsed = safe_parse(DECISION_PAYLOAD_SCHEMAS[kind], {} if payload is None else payload)
  if parsed.success:
    return PayloadCheck(ok=True, payload=zod_output(parsed.data))
  assert parsed.error
  return PayloadCheck(ok=False, issues=[{"field": ".".join(str(part) for part in issue.path), "message": issue.message} for issue in parsed.error.issues])
