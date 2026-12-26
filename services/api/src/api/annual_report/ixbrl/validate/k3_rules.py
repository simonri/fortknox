"""Preflight for the K3 iXBRL document, on top of the rules every document gets (rules.py)
(src/lib/bokslut/ixbrl/validate/k3-rules.ts). Our own checks (ACC-K3-*): the K3 forms have no calculation linkbases, so Bolagsverket's
kontrollera cannot be relied on to catch a specification that does not add up.

  - The specification of changes in equity ties: per post, opening plus movements equals closing, and the closings add up to the
    balance sheet's eget kapital (ÅRL 6 kap. 2 §, K3 6.3); the openings to last year's.
  - The kassaflödesanalys ties: likvida medel at the start, plus årets kassaflöde and the kursdifferens, equals likvida medel at the
    end; the comparative year's closing equals this year's opening (the two are the same fact, LikvidaMedel at the same date). Each
    section's lines add up to its subtotal and total, the three totals to årets kassaflöde, and the result line it starts from is the
    income statement's (the document tags that figure there, so a different one would leave the column unbalanced).
  - Required facts: a redovisningsprinciper note (K3 8.3) and a medelantal anställda note (ÅRL 5 kap. 20 §).
  - The sources are the real ones: an equity specification from the ledger, a chapter 7 kassaflödesanalys, K3's own balance sheet
    posts. A fallback built from closing balances or from the K2 mapping can be previewed, never filed."""

import re
from collections.abc import Iterator, Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal

from api.annual_report.ixbrl.k3_adapters import K3_CASH_FLOW_RESULT_LINES
from api.annual_report.ixbrl.types import IxbrlStatementRecords
from api.annual_report.ixbrl.validate.issues import PreflightIssue, error
from api.common.format import intl_decimal

type Year = Literal["current", "previous"]
type Post = Mapping[str, Any]
type CashFlowRow = Mapping[str, Any]

_YEAR_LABEL: dict[Year, str] = {"current": "räkenskapsåret", "previous": "jämförelseåret"}
_PRINCIPLES_TITLE = re.compile("redovisnings.*principer", re.IGNORECASE)
_MEDELANTAL_TITLE = re.compile("medelantal.*anst", re.IGNORECASE)


def _number(value: Any) -> Decimal:
  """An amount of the input, live or from a locked version's JSON; 0 when absent."""
  return Decimal(0) if value is None else Decimal(str(value))


def _kr(amount: Decimal) -> str:
  return f"{intl_decimal(amount)} kr"


def _equity_post(post: Post, year: Year, statements: IxbrlStatementRecords) -> Iterator[PreflightIssue]:
  label = post["label"] if year == "current" else f"{post['label']} (jämförelseåret)"
  opening, closing = _number(post["opening"]), _number(post["closing"])
  moved = sum(map(_number, post["movements"].values()), Decimal(0))
  if opening + moved != closing:
    yield error("ACC-K3-EQUITY-TIE", f"{label}: ingående {_kr(opening)} och årets förändringar {_kr(moved)} ger inte utgående {_kr(closing)}.")
  amount = statements.br.get(post["concept"])
  balance_sheet = _number(getattr(amount, year) if amount else None)
  if balance_sheet != closing:
    yield error(
      "ACC-K3-EQUITY-TIE",
      f"{label}: utgående {_kr(closing)} i förändringarna av eget kapital stämmer inte med balansräkningens {_kr(balance_sheet)}.",
    )


def _equity(equity: Mapping[str, Any], statements: IxbrlStatementRecords, *, has_previous_period: bool) -> Iterator[PreflightIssue]:
  if equity["source"] != "ledger":
    yield error(
      "ACC-K3-EQUITY-SOURCE",
      "Förändringarna i eget kapital är härledda ur utgående balanser, inte ur årets bokföring: de kan förhandsgranskas men inte lämnas in.",
    )
  for post in equity["posts"]:
    yield from _equity_post(post, "current", statements)
  # The jämförelseår is shown, and so checked, only in a statement of its own.
  if equity["placement"] == "separate_statement" and has_previous_period:
    if equity["previous"] is None:
      yield error(
        "ACC-K3-EQUITY-PREVIOUS",
        "Förändringen av eget kapital redovisas som egen rapport men jämförelseårets förändringar saknas: "
        + "välj placering i förvaltningsberättelsen eller ta fram jämförelseårets specifikation.",
      )
    for post in equity["previous"] or ():
      yield from _equity_post(post, "previous", statements)

  total = statements.totals.eget_kapital
  closing = sum((_number(post["closing"]) for post in equity["posts"]), Decimal(0))
  if closing != total.current:
    yield error("ACC-K3-EQUITY-TOTAL", f"Förändringarna i eget kapital slutar på {_kr(closing)} men balansräkningens eget kapital är {_kr(total.current)}.")
  if total.previous is not None and has_previous_period:
    opening = sum((_number(post["opening"]) for post in equity["posts"]), Decimal(0))
    if opening != total.previous:
      yield error("ACC-K3-EQUITY-TOTAL", f"Förändringarna i eget kapital börjar på {_kr(opening)} men föregående års eget kapital är {_kr(total.previous)}.")


def _cash_flow_sums(rows: Sequence[CashFlowRow], year: Year) -> Iterator[PreflightIssue]:
  """The statement's arithmetic: within each operating, investing and financing section the lines add up to the subtotal and the total
  (a subtotal carries on into the lines after it), and the three totals add up to årets kassaflöde."""
  section_totals = running = Decimal(0)
  for row in rows:
    if row["section"] == "likvida_medel":
      continue
    amount = _number(row[year])
    if row["kind"] == "line":
      running += amount
      continue
    if running != amount:
      yield error(
        "ACC-K3-KFA-SUM", f'Kassaflödesanalysen ({_YEAR_LABEL[year]}): raderna ovanför "{row["label"]}" summerar till {_kr(running)}, inte {_kr(amount)}.'
      )
    if row["kind"] == "total":
      section_totals += amount
      running = Decimal(0)
    else:
      running = amount
  arets_kassaflode = next((row for row in rows if row["key"] == "arets_kassaflode"), None)
  if arets_kassaflode and (stated := _number(arets_kassaflode[year])) != section_totals:
    yield error(
      "ACC-K3-KFA-SUM",
      f"Kassaflödesanalysen ({_YEAR_LABEL[year]}): årets kassaflöde {_kr(stated)} är inte summan av den löpande verksamheten, "
      + f"investeringsverksamheten och finansieringsverksamheten ({_kr(section_totals)}).",
    )


def _cash_flow_result_lines(rows: Sequence[CashFlowRow], year: Year, statements: IxbrlStatementRecords) -> Iterator[PreflightIssue]:
  for row in rows:
    total = K3_CASH_FLOW_RESULT_LINES.get(row["concept"] or "")
    earned = getattr(getattr(statements.totals, total), year) if total else None
    if earned is not None and (row[year] is None or _number(row[year]) != earned):
      yield error(
        "ACC-K3-KFA-RESULT",
        f"Kassaflödesanalysen ({_YEAR_LABEL[year]}) utgår från {row['label'].lower()} {_kr(_number(row[year]))}, "
        + f"men resultaträkningen visar {_kr(earned)}.",
      )


def _cash_flow(cash_flow: Mapping[str, Any], statements: IxbrlStatementRecords) -> Iterator[PreflightIssue]:
  if cash_flow["source"] != "chapter7":
    yield error(
      "ACC-K3-KFA-SOURCE",
      "Kassaflödesanalysen följer ännu inte K3 kapitel 7 (bruttoredovisade investerings- och finansieringsflöden, räntor och utdelningar "
      + "för sig): lämna den utanför årsredovisningen eller vänta på K3-uppställningen.",
    )
  if not cash_flow["reconciled"]:
    yield error("ACC-K3-KFA-TIE", "Kassaflödesanalysens kassaflöde stämmer inte med förändringen av likvida medel.")

  rows: Sequence[CashFlowRow] = cash_flow["rows"]
  by_key = {row["key"]: row for row in rows}

  def amount(key: str, year: Year) -> Decimal:
    return _number(by_key[key][year]) if key in by_key else Decimal(0)

  closing_row = by_key.get("likvida_medel_ub")
  has_previous = closing_row is not None and closing_row["previous"] is not None
  years: tuple[Year, ...] = ("current", "previous") if has_previous else ("current",)
  for year in years:
    opening, closing = amount("likvida_medel_ib", year), amount("likvida_medel_ub", year)
    if opening + amount("arets_kassaflode", year) + amount("kursdifferens_likvida_medel", year) != closing:
      yield error(
        "ACC-K3-KFA-TIE",
        f"Kassaflödesanalysen ({_YEAR_LABEL[year]}): likvida medel vid årets början {_kr(opening)} plus årets kassaflöde ger inte "
        + f"likvida medel vid årets slut {_kr(closing)}.",
      )
  for year in years:
    yield from _cash_flow_sums(rows, year)
    yield from _cash_flow_result_lines(rows, year, statements)
  previous_closing, opening = amount("likvida_medel_ub", "previous"), amount("likvida_medel_ib", "current")
  if has_previous and previous_closing != opening:
    yield error(
      "ACC-K3-KFA-TIE", f"Likvida medel vid jämförelseårets slut ({_kr(previous_closing)}) skiljer sig från likvida medel vid årets början ({_kr(opening)})."
    )


def run_k3_preflight_checks(input_: Mapping[str, Any], statements: IxbrlStatementRecords) -> Iterator[PreflightIssue]:
  k3 = input_.get("k3")
  if not k3:
    return
  if k3["balance_sheet_source"] != "k3_presentation":
    yield error(
      "ACC-K3-POSTS-SOURCE",
      "K3:s egna balansräkningsposter (uppskjuten skatt, aktuell skattefordran, balanserade utvecklingsutgifter, fond för "
      + "utvecklingsutgifter, fond för verkligt värde) redovisas ännu inte som egna poster i iXBRL-underlaget.",
    )
  yield from _equity(k3["equity"], statements, has_previous_period=bool(input_["previous_period"]))
  if k3["cash_flow"]:
    yield from _cash_flow(k3["cash_flow"], statements)
  titles = [note["title"] for note in input_["noter"]]
  if not any(map(_PRINCIPLES_TITLE.search, titles)):
    yield error("ACC-K3-PRINCIPLES", "Noten om redovisnings- och värderingsprinciper saknas (K3 punkt 8.3).")
  if not any(map(_MEDELANTAL_TITLE.search, titles)):
    yield error("ACC-K3-MEDELANTAL", "Noten om medelantalet anställda saknas (ÅRL 5 kap. 20 §).")
