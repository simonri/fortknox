"""The owner loan register as the page and the read doors show it (port of src/lib/bolaget/owner-tax/loans-view.ts): every loan with its
counterparty (name and masked identity), the låneförbud assessment, the interest per year, the reconciliation against the ledger on a
day, the 21:10 special list of a year, and the ÅRL 5:18 note."""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.dates import today_iso_stockholm
from api.corporate import people
from api.corporate.owner_tax import insiders, repository
from api.corporate.owner_tax.arl_note import BoardLoansNote, BoardNoteLoan, build_board_loans_note
from api.corporate.owner_tax.ledger import loan_account_balances
from api.corporate.owner_tax.loan_ban import LOAN_CIRCLE_LABELS_SV, LoanBanAssessment
from api.corporate.owner_tax.loans import assess_loans, loan_active_between, loan_active_on
from api.corporate.owner_tax.reconcile import reconcile_loan_accounts
from api.corporate.owner_tax.types import LOAN_EXCEPTION_LABELS_SV, LOAN_RELATION_LABELS_SV
from api.corporate.types import RegisterParty
from api.money import round_ore
from api.parties.collation import sv_key

# What the view names otherwise (owner_loan_id, party, related_to) or leaves out.
_NOT_SHOWN = {"id", "party_id", "related_to_party_id", "created_at"}


def _party_view(party_id: str, party: RegisterParty | None) -> dict[str, Any]:
  if party is None:
    return {"party_id": party_id, "name": "", "kind": "person", "identity": None}
  identity = party["org_number"] if party["kind"] == "company" else party["personnummer_masked"]
  return {"party_id": party_id, "name": party["name"], "kind": party["kind"], "identity": identity}


async def load_owner_loans_view(ctx: OperationContext, as_of: str | None = None) -> dict[str, Any]:
  """`flagged`: the active loans the check flags (no exception clears them)."""
  day = as_of or today_iso_stockholm()
  loans = await repository.owner_loans(ctx.session, ctx.company_id)
  interest = await repository.loan_interest(ctx.session, ctx.company_id)
  party_ids = dict.fromkeys(id_ for loan in loans for id_ in (loan["party_id"], loan["related_to_party_id"]) if id_)
  parties = await people.load_register_parties(ctx.session, ctx.company_id, list(party_ids))

  def party_kind(party_id: str) -> str:
    party = parties.get(party_id)
    return party["kind"] if party else "person"

  assessments = await assess_loans(ctx, [{**loan, "party_kind": party_kind(loan["party_id"])} for loan in loans])
  balances = await loan_account_balances(ctx, [loan["account"] for loan in loans if loan["account"]], day)

  def view(loan: Mapping[str, Any], loan_ban: LoanBanAssessment) -> dict[str, Any]:
    related_id = loan["related_to_party_id"]
    related = parties.get(related_id) if related_id else None
    return {
      **{key: value for key, value in loan.items() if key not in _NOT_SHOWN},
      "owner_loan_id": loan["id"],
      "party": _party_view(loan["party_id"], parties.get(loan["party_id"])),
      "related_to": {"party_id": related_id, "name": related["name"] if related else ""} if related_id else None,
      "loan_ban": loan_ban,
      "interest": [{key: row[key] for key in ("income_year", "interest_amount", "tax_withheld")} for row in interest if row["owner_loan_id"] == loan["id"]],
    }

  views = [view(loan, assessment) for loan, assessment in zip(loans, assessments, strict=True)]
  return {
    "as_of": day,
    "loans": views,
    "reconciliation": reconcile_loan_accounts(loans, balances, day),
    "flagged": sum(v["status"] == "active" and v["loan_ban"]["status"] == "prohibited" for v in views),
  }


async def special_list(ctx: OperationContext, view: Mapping[str, Any], year: int) -> list[dict[str, Any]]:
  """The loans and security granted under the business-loan exception or a dispensation that were owed at any time in the year: the list
  the company keeps for each year, ten years (ABL 21:10). The year is the calendar year; a company with a broken räkenskapsår picks the
  year its räkenskapsår ends in."""

  def row(loan: Mapping[str, Any]) -> dict[str, Any]:
    links = ", ".join(LOAN_CIRCLE_LABELS_SV[link] for link in loan["loan_ban"]["circle"])
    kept = ("owner_loan_id", "kind", "start_date", "principal", "outstanding", "interest_rate", "terms", "exception_note", "status", "repaid_on")
    return {
      **{key: loan[key] for key in kept},
      "party_name": loan["party"]["name"],
      "relation_sv": links if loan["relation"] == "none" else LOAN_RELATION_LABELS_SV[loan["relation"]],
      "exception_sv": LOAN_EXCEPTION_LABELS_SV[loan["exception"]],
    }

  rows = [
    row(loan)
    for loan in view["loans"]
    if loan["direction"] == "lends" and loan["loan_ban"]["special_list"] and loan_active_between(loan, f"{year}-01-01", f"{year}-12-31")
  ]
  name_key = await sv_key((r["party_name"] for r in rows), ctx.session)
  return sorted(rows, key=lambda r: (r["start_date"], name_key(r["party_name"])))


async def load_board_loans_note(ctx: OperationContext, balance_date: str) -> BoardLoansNote:
  """The note on loans and security to board members and the VD on a balance day, for the årsredovisning to read. Board and VD per
  company_roles on that day; a person who is both is counted as VD."""
  owed = [loan for loan in await repository.owner_loans(ctx.session, ctx.company_id) if loan["direction"] == "lends" and loan_active_on(loan, balance_date)]
  if not owed:
    return build_board_loans_note(balance_date, [])
  on_the_day = (await insiders.load_insider_timeline(ctx))(balance_date)
  items: list[BoardNoteLoan] = [
    {
      "kind": loan["kind"],
      "amount": round_ore(loan["outstanding"] if loan["kind"] == "loan" else loan["principal"]),
      "interest_rate": loan["interest_rate"],
      "terms": loan["terms"],
      "category": "ceo" if loan["party_id"] in on_the_day.ceo else "board",
    }
    for loan in owed
    if loan["party_id"] in on_the_day.ceo or loan["party_id"] in on_the_day.board
  ]
  return build_board_loans_note(balance_date, items)
