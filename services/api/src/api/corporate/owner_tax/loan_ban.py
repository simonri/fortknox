"""The låneförbud (ABL 21 kap.) for one loan or security, as far as the registers and what the user entered tell it (port of
src/lib/bolaget/owner-tax/loan-ban.ts). Conservative: a loan the check cannot clear is flagged, never refused. Pure: no I/O.

The circle (21:1): shareholders, board members and the VD of the company or another company of its group; their spouses, cohabitants and
certain relatives; legal persons they control. Holders, board members (the suppleanter too, conservatively) and the VD (and vice VD) are
read from the aktiebok and the roles; the rest comes from the loan's relation.

The exceptions (21:2): a group company; a loan used only in the borrower's business on purely commercial grounds; a shareholder holding
less than 1 % of the share capital (read from the aktiebok, and only when being a shareholder is the borrower's only link). Skatteverket
may grant dispensation (21:8). Security for a loan is covered the same way (21:3). Loans and security under the business-loan exception or
a dispensation go on the special list kept ten years (21:10).

A loan the company takes from an owner is outside the förbud."""

from typing import Final, Literal, TypedDict, cast

from api.corporate.capital.values import warning
from api.corporate.owner_tax.types import SPECIAL_LIST_EXCEPTIONS, LoanDirection, LoanException, LoanKind, LoanRelation
from api.corporate.types import PartyKind
from api.money import Number

type LoanCircleLink = Literal["holder", "board", "ceo", "group_insider", "related_person", "controlled_entity"]
type LoanBanStatus = Literal["not_applicable", "outside_circle", "exception", "prohibited"]
type LoanBanException = Literal["group_company", "business_loan", "dispensation", "small_holding"]

# Below this share of the capital a shareholder is outside the förbud (21:2), if that is their only link.
SMALL_HOLDING_PCT: Final = 1


class LoanBanInput(TypedDict):
  direction: LoanDirection
  kind: LoanKind
  relation: LoanRelation
  exception: LoanException
  party_kind: PartyKind
  # The party's share of the capital in percent when it is a holder.
  holder_capital_pct: Number | None
  is_board: bool
  is_ceo: bool


class LoanBanSummary(TypedDict):
  status: LoanBanStatus
  exception: LoanBanException | None
  # Goes on the 21:10 special list.
  special_list: bool


class LoanBanAssessment(LoanBanSummary):
  circle: list[LoanCircleLink]
  warnings: list[dict[str, str]]


LOAN_CIRCLE_LABELS_SV: Final[dict[LoanCircleLink, str]] = {
  "holder": "Aktieägare",
  "board": "Styrelseledamot",
  "ceo": "Verkställande direktör",
  "group_insider": "Insider i koncernbolag",
  "related_person": "Närstående",
  "controlled_entity": "Bolag som kontrolleras av en insider",
}


def _assessment(
  status: LoanBanStatus,
  circle: list[LoanCircleLink],
  *warnings: dict[str, str],
  exception: LoanBanException | None = None,
  special_list: bool = False,
) -> LoanBanAssessment:
  return {"status": status, "circle": circle, "exception": exception, "special_list": special_list, "warnings": list(warnings)}


def _circle(input_: LoanBanInput) -> list[LoanCircleLink]:
  circle: list[LoanCircleLink] = []
  if input_["holder_capital_pct"] is not None and input_["holder_capital_pct"] > 0:
    circle.append("holder")
  if input_["is_board"]:
    circle.append("board")
  if input_["is_ceo"]:
    circle.append("ceo")
  if input_["relation"] != "none":
    circle.append(input_["relation"])
  return circle


def assess_loan_ban(input_: LoanBanInput) -> LoanBanAssessment:
  if input_["direction"] == "borrows":
    return _assessment("not_applicable", [])
  circle = _circle(input_)
  if not circle:
    return _assessment("outside_circle", circle)

  what_sv, what_en = ("Säkerheten", "The security") if input_["kind"] == "security" else ("Lånet", "The loan")
  exception, holding = input_["exception"], input_["holder_capital_pct"]
  if exception == "group_company" and input_["party_kind"] == "person":
    group_only = warning(
      "LOAN_BAN_GROUP_EXCEPTION_PERSON",
      f"{what_sv} gäller en fysisk person: undantaget för koncernföretag (21 kap. 2 § ABL) gäller bara lån till ett annat bolag i koncernen.",
      f"{what_en} is to a natural person: the group company exception (ABL 21:2) only covers loans to another company of the group.",
    )
    return _assessment("prohibited", circle, group_only)
  if exception != "none":
    if exception not in SPECIAL_LIST_EXCEPTIONS:
      return _assessment("exception", circle, exception=exception)
    listed = warning(
      "LOAN_SPECIAL_LIST",
      f"{what_sv} ska föras in i den särskilda förteckningen som bolaget upprättar för varje räkenskapsår och bevarar i tio år (21 kap. 10 § ABL).",
      f"{what_en} goes on the special list the company keeps for each financial year and retains for ten years (ABL 21:10).",
    )
    return _assessment("exception", circle, listed, exception=cast(LoanBanException, exception), special_list=True)
  if circle == ["holder"] and holding is not None and holding < SMALL_HOLDING_PCT:
    return _assessment("exception", circle, exception="small_holding")
  prohibited = warning(
    "LOAN_BAN_PROHIBITED",
    f"{what_sv} omfattas av låneförbudet i 21 kap. 1 § ABL (aktieägare, styrelseledamot, VD eller närstående). Kontrollera om ett undantag i "
    + "21 kap. 2 § gäller eller om Skatteverket har gett dispens (21 kap. 8 §). Ett förbjudet lån ska betalas tillbaka (21 kap. 11 §).",
    f"{what_en} falls under the loan prohibition in ABL 21:1 (shareholder, board member, VD or a related person). Check whether an exception "
    + "in 21:2 applies or Skatteverket granted dispensation (21:8). A prohibited loan must be repaid (21:11).",
  )
  return _assessment("prohibited", circle, prohibited)
