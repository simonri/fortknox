"""The agenda a new meeting starts with (port of src/lib/bolaget/meetings/template.ts). An årsstämma is prefilled from the company's own
records (ABL 7:11): the årsredovisning for the fiscal year (the latest version, else the narrative: the board's proposal and the proposed
dividend), discharge for every board member and VD in office during the year, re-election of the board and the revisor in office on the
meeting day, and fees. Other meetings get the procedural items only.

Texts stay empty: the minutes compose each sentence from the terms (minutes_text.py), so editing the terms edits the minutes."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Final, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.fiscal_year_service import OperationContext
from api.corporate import service, share_register
from api.corporate.disposition_sentence import proposal_text_without_amounts
from api.corporate.meetings import repository
from api.corporate.meetings.payloads import AUDITOR_ELECTION_ROLES, BOARD_ELECTION_ROLES
from api.corporate.meetings.repository import MeetingFiscalPeriod
from api.corporate.meetings.rules import dividend_per_share, held_during
from api.corporate.meetings.types import DecisionKind, MeetingKind, MeetingOrgan
from api.corporate.types import BOARD_MEMBER_ROLES
from api.money import from_double, to_double


class DispositionAmounts(TypedDict):
  total: Decimal
  carried_forward: Decimal


class AnnualReportProposal(TypedDict):
  """The board's proposal for the year, from the årsredovisning."""

  version_id: str | None
  resultatdisposition: str | None
  proposed_dividend: Decimal
  amounts: DispositionAmounts | None


class DecisionDraft(TypedDict):
  kind: DecisionKind
  title: str
  text: str | None
  payload: dict[str, Any]


class ArsstammaTemplateInput(TypedDict):
  fiscal_period: MeetingFiscalPeriod
  annual_report: AnnualReportProposal | None
  # {party_id, name, role}
  board: list[dict[str, Any]]
  # {party_id, name, kind, org_number, role}
  auditors: list[dict[str, Any]]
  # {party_id, name, roles}
  discharge: list[dict[str, Any]]
  total_shares: int


_TERM: Final = "intill slutet av nästa årsstämma"


def _draft(kind: DecisionKind, title: str, payload: dict[str, Any]) -> DecisionDraft:
  return {"kind": kind, "title": title, "text": None, "payload": payload}


def _procedural(*items: tuple[str, str]) -> list[DecisionDraft]:
  return [_draft("ovrigt", title, {"topic": topic}) for topic, title in items]


_STAMMA_OPENING: Final = (
  ("oppnande", "Stämmans öppnande"),
  ("val_ordforande", "Val av ordförande och protokollförare vid stämman"),
  ("rostlangd", "Upprättande och godkännande av röstlängd"),
  ("val_justerare", "Val av justeringsperson"),
  ("kallelse", "Prövning av om stämman blivit behörigen sammankallad"),
  ("dagordning", "Godkännande av dagordning"),
)
_STAMMA_CLOSING: Final = ("avslutande", "Stämmans avslutande")


def build_arsstamma_template(input_: ArsstammaTemplateInput) -> list[DecisionDraft]:
  """The årsstämma's agenda, prefilled. Pure."""
  period_id, report, total_shares = input_["fiscal_period"]["id"], input_["annual_report"], input_["total_shares"]
  has_auditor = any(a["role"] != "revisorssuppleant" for a in input_["auditors"])
  dividend = report["proposed_dividend"] if report else Decimal(0)
  amounts = report["amounts"] if report else None
  out = [
    *_procedural(
      *_STAMMA_OPENING,
      ("framlaggande", "Framläggande av årsredovisningen och revisionsberättelsen" if has_auditor else "Framläggande av årsredovisningen"),
    ),
    _draft(
      "faststallande_rr_br",
      "Fastställande av resultaträkningen och balansräkningen",
      {"fiscal_period_id": period_id, "annual_report_version_id": report["version_id"] if report else None},
    ),
    _draft(
      "resultatdisposition",
      "Dispositioner beträffande bolagets vinst eller förlust enligt den fastställda balansräkningen",
      {
        "fiscal_period_id": period_id,
        "follows_board_proposal": True,
        "available_amount": amounts["total"] if amounts else None,
        "dividend_total": dividend if dividend > 0 else None,
        "carried_forward": amounts["carried_forward"] if amounts else None,
        "board_proposal_text": report["resultatdisposition"] if report else None,
      },
    ),
  ]
  if dividend > 0 and total_shares > 0:
    out.append(
      _draft(
        "utdelning",
        "Utdelning",
        {
          "amount_per_share": dividend_per_share(dividend, total_shares)["per_share"],
          "share_count": total_shares,
          "total_amount": dividend,
          "payment_date": None,
          "share_class_code": None,
          "fiscal_period_id": period_id,
        },
      )
    )
  out += [
    _draft(
      "ansvarsfrihet",
      "Ansvarsfrihet för styrelseledamöterna och den verkställande direktören",
      {
        "fiscal_period_id": period_id,
        "persons": [{"party_id": p["party_id"], "name": p["name"], "roles": p["roles"], "granted": True} for p in input_["discharge"]],
      },
    ),
    _draft(
      "arvoden",
      "Arvoden åt styrelsen och revisorn" if has_auditor else "Arvoden åt styrelsen",
      {"board_fees": [], "board_fee_total": None, "auditor_fee": "enligt godkänd räkning" if has_auditor else None},
    ),
    _draft(
      "val_styrelse",
      "Val av styrelse och styrelsesuppleant" if any(b["role"] == "styrelsesuppleant" for b in input_["board"]) else "Val av styrelse",
      {"members": [{"party_id": b["party_id"], "name": b["name"], "role": b["role"]} for b in input_["board"]], "term": _TERM},
    ),
  ]
  if input_["auditors"]:
    out.append(
      _draft(
        "val_revisor",
        "Val av revisor",
        {
          "auditors": [
            {"party_id": a["party_id"], "name": a["name"], "kind": a["kind"], "org_number": a["org_number"], "role": a["role"]} for a in input_["auditors"]
          ],
          "term": _TERM,
          "no_auditor": False,
        },
      )
    )
  return [*out, *_procedural(_STAMMA_CLOSING)]


def build_procedural_template(kind: MeetingKind, organ: MeetingOrgan) -> list[DecisionDraft]:
  """The procedural items of an extra stämma or a board meeting. A per capsulam decision has none."""
  if kind == "per_capsulam":
    return []
  if organ == "styrelse":
    return _procedural(
      ("oppnande", "Mötets öppnande"),
      ("val_justerare", "Val av justerare"),
      ("dagordning", "Godkännande av dagordning"),
      ("avslutande", "Mötets avslutande"),
    )
  return _procedural(*_STAMMA_OPENING, _STAMMA_CLOSING)


def _disposition_amounts(amounts: Any) -> DispositionAmounts | None:
  if not isinstance(amounts, dict):
    return None
  total, carried = amounts.get("total"), amounts.get("carried_forward")
  if type(total) not in (int, float) or type(carried) not in (int, float):
    return None
  return {"total": from_double(to_double(total)), "carried_forward": from_double(to_double(carried))}


async def load_annual_report_proposal(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> AnnualReportProposal | None:
  """The board's proposal for the year: from the latest årsredovisning version that is not superseded (its report_data is what the board
  signed), else from the narrative (the proposal and dividend the user entered)."""
  version = await repository.latest_annual_report(session, company_id, fiscal_period_id)
  report = (version[1] or {}).get("forvaltningsberattelse") if version else None
  if version and report is not None:
    return {
      "version_id": version[0],
      "resultatdisposition": report.get("resultatdisposition"),
      "proposed_dividend": from_double(to_double(report.get("proposed_dividend") or 0)),
      "amounts": _disposition_amounts(report.get("resultatdisposition_amounts")),
    }
  narrative = await repository.narrative_proposal(session, company_id, fiscal_period_id)
  if narrative is None:
    return None
  text, dividend = narrative
  proposed = dividend if dividend is not None else Decimal(0)
  return {"version_id": None, "resultatdisposition": proposal_text_without_amounts(text, proposed), "proposed_dividend": proposed, "amounts": None}


def _discharged(roles: Sequence[Mapping[str, Any]], period: MeetingFiscalPeriod) -> list[dict[str, Any]]:
  """ABL 7:11 p. 3: discharge for the board members and the VD who served during the year, each with the roles they held."""
  out: dict[str, dict[str, Any]] = {}
  for r in roles:
    if r["role"] not in (*BOARD_MEMBER_ROLES, "vd") or not held_during(r, period["period_start"], period["period_end"]):
      continue
    entry = out.setdefault(r["party_id"], {"party_id": r["party_id"], "name": _name(r), "roles": []})
    if r["role"] not in entry["roles"]:
      entry["roles"].append(r["role"])
  return list(out.values())


def _name(role: Mapping[str, Any]) -> str:
  return role["party"]["name"] if role["party"] else "okänd"


async def load_arsstamma_template_input(ctx: OperationContext, fiscal_period: MeetingFiscalPeriod, meeting_date: str) -> ArsstammaTemplateInput:
  """Everything the årsstämma template reads, loaded for one fiscal year and meeting day."""
  annual_report = await load_annual_report_proposal(ctx.session, ctx.company_id, fiscal_period["id"])
  roles = (await service.load_roles(ctx, meeting_date))["roles"]
  register = await share_register.load_share_register_data(ctx, meeting_date)
  active = [r for r in roles if r["active"]]
  return {
    "fiscal_period": fiscal_period,
    "annual_report": annual_report,
    "board": [{"party_id": r["party_id"], "name": _name(r), "role": r["role"]} for r in active if r["role"] in BOARD_ELECTION_ROLES],
    "auditors": [
      {
        "party_id": r["party_id"],
        "name": _name(r),
        "kind": r["party"]["kind"] if r["party"] else "person",
        "org_number": r["party"]["org_number"] if r["party"] else None,
        "role": r["role"],
      }
      for r in active
      if r["role"] in AUDITOR_ELECTION_ROLES
    ],
    "discharge": _discharged(roles, fiscal_period),
    "total_shares": register["summary"]["total_shares"],
  }
