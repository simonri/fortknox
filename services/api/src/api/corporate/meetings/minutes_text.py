"""What each paragraph of the minutes says when no one wrote its text (port of src/lib/bolaget/meetings/minutes-text.ts): the sentence is
composed from the decision's terms and the meeting, so the minutes always match the payload the registers and the bookings read. A text a
person wrote wins. Swedish only, like every statutory document."""

from collections.abc import Callable, Mapping, Sequence
from typing import Any, Final, Literal, TypedDict, get_args

from api.common.format import intl_decimal
from api.common.pdf.number_text import pdf_amount, pdf_number_text
from api.common.zod import js_trim
from api.corporate.meetings import payloads
from api.corporate.meetings.rules import JusterareState
from api.corporate.meetings.types import DecisionKind, MeetingKind, MeetingOrgan
from api.money import Number


def format_kr(n: Number) -> str:
  return f"{pdf_amount(n)} kr"


def format_int(n: Number) -> str:
  return pdf_number_text(intl_decimal(n, maximum_fraction_digits=0))


def join_names(names: Sequence[str]) -> str:
  """A, B och C."""
  listed = [name for name in names if name]
  if len(listed) <= 1:
    return "".join(listed)
  return f"{', '.join(listed[:-1])} och {listed[-1]}"


# The procedural items of a meeting (kind ovrigt, payload.topic).
type ProceduralTopic = Literal[
  "oppnande", "val_ordforande", "rostlangd", "val_justerare", "kallelse", "dagordning", "framlaggande", "avslutande"
]
PROCEDURAL_TOPICS: Final[tuple[ProceduralTopic, ...]] = get_args(ProceduralTopic.__value__)


class MinutesPeriod(TypedDict):
  period_start: str
  period_end: str


class MinutesTextContext(TypedDict):
  kind: MeetingKind
  organ: MeetingOrgan
  meeting_date: str
  kallelse_date: str | None
  kallelse_method: str | None
  chair_name: str | None
  secretary_name: str | None
  adjuster_names: list[str]
  justering: JusterareState
  fiscal_period: MinutesPeriod | None
  has_auditor: bool


def _sentences(*parts: str | None) -> str:
  return " ".join(part for part in parts if part)


def _period_text(ctx: MinutesTextContext) -> str:
  period = ctx["fiscal_period"]
  return f"räkenskapsåret {period['period_start']} till {period['period_end']}" if period else "räkenskapsåret"


def _adjusters_text(ctx: MinutesTextContext) -> str:
  if ctx["adjuster_names"]:
    return f"Att jämte ordföranden justera protokollet valdes {join_names(ctx['adjuster_names'])}."
  match ctx["justering"]:
    case "not_needed_holds_all_shares":
      return (
        "Då ordföranden och protokollföraren tillsammans företrädde samtliga aktier valdes ingen justeringsperson (7 kap. 48 § aktiebolagslagen)."
      )
    case "not_needed_single_member_board":
      return "Styrelsen har en ledamot; ingen justeringsperson valdes."
    case "covered_by_board_signatures":
      return "Protokollet justeras av de närvarande ledamöterna."
    case _:
      return "Ingen justeringsperson valdes."


def _procedural_text(topic: str | None, ctx: MinutesTextContext) -> str:
  meeting, capital = ("mötet", "Mötet") if ctx["organ"] == "styrelse" else ("stämman", "Stämman")
  chair, secretary = ctx["chair_name"], ctx["secretary_name"]
  match topic:
    case "oppnande":
      return f"{capital} öppnades{f' av {chair}' if chair else ''}."
    case "val_ordforande":
      return _sentences(
        f"Till ordförande vid {meeting} valdes {chair}." if chair else f"Ordförande vid {meeting} valdes.",
        f"Till protokollförare utsågs {secretary}." if secretary else None,
      )
    case "rostlangd":
      return "Röstlängden enligt bilaga 1 upprättades och godkändes."
    case "val_justerare":
      return _adjusters_text(ctx)
    case "kallelse":
      method = f" genom {ctx['kallelse_method']}" if ctx["kallelse_method"] else ""
      return _sentences(
        f"{capital} förklarades behörigen sammankallad.",
        f"Kallelse skedde {ctx['kallelse_date']}{method}." if ctx["kallelse_date"] else None,
      )
    case "dagordning":
      return "Dagordningen godkändes."
    case "framlaggande":
      return f"Årsredovisningen{' och revisionsberättelsen' if ctx['has_auditor'] else ''} för {_period_text(ctx)} lades fram."
    case "avslutande":
      return f"{capital} avslutades."
    case _:
      return ""


type _Terms = Mapping[str, Any]


def _term(p: _Terms) -> str:
  return f" för tiden {p['term']}" if p.get("term") else ""


def _disposition(p: _Terms, who: str, _ctx: MinutesTextContext) -> str:
  available, carried, dividend = p.get("available_amount"), p.get("carried_forward"), p.get("dividend_total")
  intro = f"Till stämmans förfogande stod {format_kr(available)}. " if available is not None else ""
  follows = "i enlighet med styrelsens förslag " if p["follows_board_proposal"] else ""
  if carried is not None:
    paid = f"{format_kr(dividend)} delas ut till aktieägarna och " if dividend and dividend > 0 else ""
    return f"{intro}{who} beslutade {follows}att {paid}{format_kr(carried)} balanseras i ny räkning."
  if p.get("board_proposal_text"):
    return f"{intro}{who} beslutade {follows}om disposition av resultatet: {p['board_proposal_text']}"
  return f"{intro}{who} beslutade {follows}om disposition av resultatet."


def _dividend(p: _Terms, who: str, _ctx: MinutesTextContext) -> str:
  series = f" av serie {p['share_class_code']}" if p.get("share_class_code") else ""
  payment = f"Betalningsdag är {p['payment_date']}." if p.get("payment_date") else "Betalningsdag bestäms senare."
  amounts = f"{format_kr(p['amount_per_share'])} per aktie, totalt {format_kr(p['total_amount'])} på {format_int(p['share_count'])} aktier"
  return f"{who} beslutade om utdelning med {amounts}{series}. {payment}"


def _discharge(p: _Terms, who: str, ctx: MinutesTextContext) -> str:
  granted = [person["name"] for person in p["persons"] if person["granted"]]
  denied = [person["name"] for person in p["persons"] if not person["granted"]]
  return _sentences(
    f"{who} beviljade {join_names(granted)} ansvarsfrihet för förvaltningen under {_period_text(ctx)}." if granted else None,
    f"{who} beviljade inte {join_names(denied)} ansvarsfrihet." if denied else None,
  )


def _board_election(p: _Terms, who: str, _ctx: MinutesTextContext) -> str:
  if not p["members"]:
    return f"{who} valde ingen styrelse."

  def names(role: str) -> list[str]:
    return [m["name"] for m in p["members"] if m["role"] == role]

  term = _term(p)
  members, chair, deputies = names("styrelseledamot"), names("styrelseordforande"), names("styrelsesuppleant")
  return _sentences(
    f"Till {'styrelseledamot' if len(members) == 1 else 'styrelseledamöter'} valdes {join_names(members)}{term}." if members else None,
    f"Till styrelsens ordförande valdes {join_names(chair)}{term}." if chair else None,
    f"Till {'styrelsesuppleant' if len(deputies) == 1 else 'styrelsesuppleanter'} valdes {join_names(deputies)}{term}." if deputies else None,
  )


def _auditor_election(p: _Terms, _who: str, _ctx: MinutesTextContext) -> str:
  if p["no_auditor"] or not p["auditors"]:
    return "Bolaget har ingen revisor; ingen revisor valdes."
  term = _term(p)
  main = [a["name"] for a in p["auditors"] if a["role"] != "revisorssuppleant"]
  deputies = [a["name"] for a in p["auditors"] if a["role"] == "revisorssuppleant"]
  return _sentences(
    f"Till revisor valdes {join_names(main)}{term}." if main else None,
    f"Till revisorssuppleant valdes {join_names(deputies)}{term}." if deputies else None,
  )


def _fees(p: _Terms, who: str, _ctx: MinutesTextContext) -> str:
  if p["board_fees"]:
    board = f"Arvode till styrelsen utgår med {join_names([f'{format_kr(f["amount"])} till {f["name"]}' for f in p['board_fees']])}."
  elif p.get("board_fee_total"):
    board = f"Arvode till styrelsen utgår med totalt {format_kr(p['board_fee_total'])}."
  else:
    board = "Inget arvode utgår till styrelsen."
  auditor = f"Arvode till revisorn utgår {p['auditor_fee']}." if p.get("auditor_fee") else None
  return _sentences(f"{who} beslutade om arvoden.", board, auditor)


def _articles(p: _Terms, who: str, _ctx: MinutesTextContext) -> str:
  sections = f" ({p['sections']})" if p.get("sections") else ""
  wording = f" Ny lydelse: {p['new_wording']}" if p.get("new_wording") else ""
  return f"{who} beslutade att ändra bolagsordningen{sections}.{wording}"


def _new_issue(p: _Terms, who: str, _ctx: MinutesTextContext) -> str:
  series = f" av serie {p['share_class_code']}" if p.get("share_class_code") else ""
  subscription = f" Teckning sker senast {p['subscription_end']}." if p.get("subscription_end") else ""
  payment = f" Betalning sker senast {p['payment_date']}." if p.get("payment_date") else ""
  shares = f"{format_int(p['share_count'])} aktier{series}"
  return f"{who} beslutade om nyemission av {shares} till en teckningskurs om {format_kr(p['price_per_share'])} per aktie.{subscription}{payment}"


def _bonus_issue(p: _Terms, who: str, _ctx: MinutesTextContext) -> str:
  shares = f" med {format_int(p['new_share_count'])} nya aktier" if p.get("new_share_count") else " utan nya aktier"
  source = f", genom överföring från {p['source']}" if p.get("source") else ""
  return f"{who} beslutade att öka aktiekapitalet med {format_kr(p['amount'])} genom fondemission{shares}{source}."


_REDUCTION_PURPOSES: Final = {
  "tackning_forlust": "för täckning av förlust",
  "aterbetalning": "för återbetalning till aktieägarna",
  "fri_fond": "för avsättning till fritt eget kapital",
}


def _reduction(p: _Terms, who: str, _ctx: MinutesTextContext) -> str:
  purpose = f" {_REDUCTION_PURPOSES[p['purpose']]}" if p.get("purpose") else ""
  cancelled = f" genom indragning av {format_int(p['cancelled_share_count'])} aktier" if p.get("cancelled_share_count") else ""
  return f"{who} beslutade att minska aktiekapitalet med {format_kr(p['amount'])}{purpose}{cancelled}."


def _options(p: _Terms, who: str, _ctx: MinutesTextContext) -> str:
  exercise = f" Optionerna kan utnyttjas till och med {p['exercise_end']}." if p.get("exercise_end") else ""
  terms = f"{format_int(p['option_count'])} teckningsoptioner med en teckningskurs för aktie om {format_kr(p['strike_price'])}"
  return f"{who} beslutade om emission av {terms}.{exercise}"


def _contribution_repayment(p: _Terms, who: str, _ctx: MinutesTextContext) -> str:
  recipients = join_names([f"{r['name']} ({format_kr(r['amount'])})" for r in p["recipients"]])
  to = f" till {recipients}" if p["recipients"] else ""
  payment = f" Betalning sker {p['payment_date']}." if p.get("payment_date") else ""
  return f"{who} beslutade att återbetala villkorat aktieägartillskott med totalt {format_kr(p['total_amount'])}{to}.{payment}"


_COMPOSE: Final[dict[DecisionKind, Callable[[_Terms, str, MinutesTextContext], str]]] = {
  "ovrigt": lambda p, _who, ctx: _procedural_text(p.get("topic"), ctx),
  "resultatdisposition": _disposition,
  "utdelning": _dividend,
  "ansvarsfrihet": _discharge,
  "val_styrelse": _board_election,
  "val_revisor": _auditor_election,
  "arvoden": _fees,
  "andrad_bolagsordning": _articles,
  "nyemission": _new_issue,
  "fondemission": _bonus_issue,
  "minskning": _reduction,
  "optioner": _options,
  "aterbetalning_villkorat_tillskott": _contribution_repayment,
}


def decision_text(decision: Mapping[str, Any], ctx: MinutesTextContext) -> str:
  """The text of a paragraph: the person's own, else composed from its terms. `decision`: {kind, text, payload, outcome}. Empty when the
  terms do not fit the kind."""
  own = js_trim(decision["text"] or "")
  if own:
    return own
  if decision["outcome"] == "bordlagd":
    return "Frågan bordlades."
  if decision["outcome"] == "avslagen":
    return "Förslaget avslogs."
  who = "Styrelsen" if ctx["organ"] == "styrelse" else "Stämman"
  kind = decision["kind"]
  if kind == "faststallande_rr_br":
    return f"{who} fastställde resultaträkningen och balansräkningen för {_period_text(ctx)}."
  parsed = payloads.parse_decision_payload(kind, decision["payload"])
  return _COMPOSE[kind](parsed.payload, who, ctx) if parsed.ok else ""
