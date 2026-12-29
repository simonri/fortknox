"""Values derived from the answers that several documents print the same way (port of src/lib/formation/documents/facts.ts): the
bolagsordning's limits, the share number ranges, the fiscal year, role and bank labels, and the e-service fees.

Sources (checked 2026-11-19): Bolagsverket fees page 2026-07-20 (2,400 kr registration, 250 kr beneficial owner, e-service); ABL 3 kap. 1 §
(min capital at least a quarter of max, share counts in the same proportion); ABL 8 kap. 3 § (a board with fewer than three members has a
deputy); verksamt.se step 4 prefills ledamöter 1 to 10 and suppleanter 0 to 10; Bolagsverket "Räkenskapsår": twelve months from the first
day of a month, the first year starts at registration, BFL 3 kap. 3 § lets it run at most eighteen months."""

import calendar
from typing import Final, TypedDict

from api.corporate.formation import fiscal_year
from api.corporate.formation.answers import Answers, BankId, Party, RoleKey, board_members, deputies, founders
from api.corporate.formation.constants import BOLAGSVERKET_FEES

REGISTRATION_FEE: Final = BOLAGSVERKET_FEES["registration"]
BENEFICIAL_OWNER_FEE: Final = BOLAGSVERKET_FEES["beneficialOwner"]


class BoardLimits(TypedDict):
  membersMin: int
  membersMax: int
  deputiesMin: int
  deputiesMax: int


def board_limits(a: Answers) -> BoardLimits:
  members = len(board_members(a))
  return {
    "membersMin": 1,
    "membersMax": max(10, members),
    # With one or two members the law requires a deputy, so the floor follows.
    "deputiesMin": 1 if members < 3 else 0,
    "deputiesMax": max(10, len(deputies(a))),
  }


class CapitalLimits(TypedDict):
  capitalMin: int
  capitalMax: int
  sharesMin: int
  sharesMax: int


def capital_limits(a: Answers) -> CapitalLimits:
  """The founding capital as the floor and four times it as the ceiling, same for shares."""
  amount, shares = a["capital"]["amount"], a["capital"]["shares"]
  return {"capitalMin": amount, "capitalMax": amount * 4, "sharesMin": shares, "sharesMax": shares * 4}


# `from` is a Python keyword.
ShareRange = TypedDict("ShareRange", {"party": Party, "from": int, "to": int, "count": int})


def share_ranges(a: Answers) -> list[ShareRange]:
  """Share numbers in party order starting at 1, founders only."""
  out: list[ShareRange] = []
  first = 1
  for party in founders(a):
    shares = party["shares"]
    out.append({"party": party, "from": first, "to": first + shares - 1, "count": shares})
    first += shares
  return out


def range_text(r: ShareRange) -> str:
  return str(r["from"]) if r["from"] == r["to"] else f"{r['from']}-{r['to']}"


def ownership_percent(a: Answers, p: Party) -> float:
  """A founder's share of all subscribed shares, 0-100."""
  total = sum(f["shares"] for f in founders(a))
  return p["shares"] / total * 100 if total > 0 else 0


MONTHS: Final = ("januari", "februari", "mars", "april", "maj", "juni", "juli", "augusti", "september", "oktober", "november", "december")


def _last_day_text(month: int) -> str:
  # February's last day moves with leap years, so it is named, not numbered.
  return "den sista februari" if month == 2 else f"den {calendar.monthrange(2025, month)[1]} {MONTHS[month - 1]}"


def fiscal_year_text(start_month: int) -> str:
  """ "från den 1 januari till den 31 december" """
  return f"från den 1 {MONTHS[start_month - 1]} till {fiscal_year_end_text(start_month)}"


def fiscal_year_short(start_month: int) -> str:
  """ "1 januari till 31 december", for form fields."""
  return fiscal_year_text(start_month).removeprefix("från den ").replace(" till den ", " till ", 1)


# extended: the founder asked for a longer first year and it fits within 18 months. extensionRefused: it would exceed them.
FirstFiscalYear = TypedDict("FirstFiscalYear", {"from": str, "to": str, "extended": bool, "extensionRefused": bool})


def first_fiscal_year(a: Answers, registration_date: str) -> FirstFiscalYear:
  """The first fiscal year for a company registered on `registration_date`. The year has one definition (`formation/fiscal_year.py`);
  the builders add only whether a longer year was asked for but did not fit."""
  extend = a["extendFirstYear"]
  year = fiscal_year.first_fiscal_year(registration_date, a["fiscalYearStartMonth"], extend)
  return {"from": year["start"], "to": year["end"], "extended": year["extended"], "extensionRefused": extend and not year["extended"]}


def fiscal_year_end_text(start_month: int) -> str:
  """ "den 31 december": the last day of a fiscal year that starts in `start_month`."""
  return _last_day_text(fiscal_year.year_end_month(start_month))


def first_fiscal_year_sentence(a: Answers) -> str:
  """The first fiscal year in words, before the registration date is known."""
  base = "Det första räkenskapsåret börjar den dag Bolagsverket registrerar bolaget"
  end = fiscal_year_end_text(a["fiscalYearStartMonth"])
  if a["extendFirstYear"]:
    return f"{base} och förlängs till {end} året därpå, om det första året då blir högst 18 månader."
  return f"{base} och slutar {end} närmast efter registreringen."


def first_fiscal_year_short(a: Answers) -> str:
  """The same for a form field: "Från registreringen till och med den 31 december närmast efter"."""
  end = fiscal_year_end_text(a["fiscalYearStartMonth"])
  if a["extendFirstYear"]:
    return f"Förlängt: från registreringen till och med {end} året därpå (högst 18 månader)"
  return f"Från registreringen till och med {end} närmast efter"


# The role checkboxes in verksamt.se step 4.
ROLE_LABEL: Final[dict[RoleKey, str]] = {"ledamot": "Styrelseledamot", "suppleant": "Styrelsesuppleant", "ordforande": "Styrelseordförande", "vd": "VD"}
_ROLE_ORDER: Final[tuple[RoleKey, ...]] = ("ledamot", "ordforande", "suppleant", "vd")


def role_labels(p: Party) -> list[str]:
  """ "Stiftare, Styrelseledamot, VD" in the e-service's order."""
  roles = p["roles"] if p["type"] == "person" else ()
  return [*(["Stiftare"] if p["shares"] > 0 else []), *(ROLE_LABEL[role] for role in _ROLE_ORDER if role in roles)]


BANK_LABEL: Final[dict[BankId, str]] = {
  "seb": "SEB",
  "swedbank": "Swedbank",
  "handelsbanken": "Handelsbanken",
  "nordea": "Nordea",
  "danske": "Danske Bank",
  "lunar": "Lunar",
  "svea": "Svea Bank",
  "other": "Er bank",
}


def bank_label(a: Answers) -> str | None:
  return BANK_LABEL[a["bank"]] if a["bank"] else None
