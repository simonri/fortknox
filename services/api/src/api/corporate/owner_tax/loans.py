"""The owner loan register (ABL 21 kap.; port of src/lib/bolaget/owner-tax/loans.ts): loans between the company and its owners, board, VD
and related persons, security the company gave for them, and the interest per year. Nothing here books: the loan itself is booked as any
other verifikat, and the register is reconciled against the ledger (reconcile.py). The låneförbud check (loan_ban.py) answers warnings on
every write and never refuses."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Final, TypedDict

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.dates import today_iso_stockholm
from api.common.invariants.org_number import normalize_org_number
from api.common.zod import js_trim
from api.corporate import people
from api.corporate import repository as corporate_repository
from api.corporate.capital import ku31
from api.corporate.capital.values import date_or_none, kr, refused, uuid_or_none, warning
from api.corporate.owner_tax import insiders, repository
from api.corporate.owner_tax.errors import owner_tax_operation
from api.corporate.owner_tax.loan_ban import LoanBanAssessment, LoanBanSummary, assess_loan_ban
from api.corporate.owner_tax.types import DEFAULT_LOAN_ACCOUNTS, RELATIONS_WITH_INSIDER, account_fits_direction
from api.corporate.people import PartyRef
from api.corporate.types import PartyKind
from api.money import round_ore

# Preliminary tax a fåmansföretag withholds on interest to a delägare (SFL 10:15).
OWNER_INTEREST_WITHHOLDING: Final = Decimal("0.3")


class FamansAnswer(TypedDict):
  famansforetag: bool
  confirmed: bool


class ResolvedParty(TypedDict):
  party_id: str | None
  name: str | None
  kind: PartyKind


def loan_active_between(loan: Mapping[str, Any], from_: str, to: str) -> bool:
  """Whether a loan was owed at any time on or after `from_` and on or before `to`."""
  if loan["status"] == "cancelled" or loan["start_date"] > to:
    return False
  return loan["repaid_on"] is None or loan["repaid_on"] >= from_


def loan_active_on(loan: Mapping[str, Any], day: str) -> bool:
  """Whether a loan is owed on a day (repaid on that day counts as repaid)."""
  if loan["status"] == "cancelled" or loan["start_date"] > day:
    return False
  return loan["repaid_on"] is None or loan["repaid_on"] > day


async def assess_loans(ctx: OperationContext, loans: Sequence[Mapping[str, Any]]) -> list[LoanBanAssessment]:
  """The låneförbud assessment of each loan ({party_id, party_kind, kind, direction, relation, exception, start_date}), the registers read
  on its start date and today."""
  if not loans:
    return []
  timeline = await insiders.load_insider_timeline(ctx)
  today = today_iso_stockholm()

  def assess(loan: Mapping[str, Any]) -> LoanBanAssessment:
    started = loan["start_date"]
    facts = insiders.insider_facts(timeline, loan["party_id"], [started] if started > today else [started, today])
    return assess_loan_ban(
      {
        "direction": loan["direction"],
        "kind": loan["kind"],
        "relation": loan["relation"],
        "exception": loan["exception"],
        "party_kind": loan["party_kind"],
        **facts,
      }
    )

  return [assess(loan) for loan in loans]


async def famans_for_year(ctx: OperationContext, year: int) -> FamansAnswer:
  """The fåmansföretag answer of a year: the one confirmed for KU31, else what the aktiebok suggests."""
  settings = await ku31.load_ku31_settings(ctx, year)
  if settings and settings["famansforetag"] is not None:
    return {"famansforetag": settings["famansforetag"], "confirmed": True}
  return {"famansforetag": (await ku31.famans_derivation_for(ctx, year))["derived"], "confirmed": False}


def _check_shape(loan: Mapping[str, Any]) -> OperationOutcome | None:
  """The rules every write applies to the loan's shape; None when they hold."""
  account, principal, outstanding = loan["account"], loan["principal"], loan["outstanding"]
  if loan["kind"] == "security" and loan["direction"] != "lends":
    return refused("VALIDATION_ERROR", "En säkerhet är något bolaget ställer: välj riktningen bolaget lånar ut.")
  if loan["kind"] == "loan" and not account:
    return refused("OWNER_LOAN_ACCOUNT_INVALID")
  if account and not account_fits_direction(account, loan["direction"]):
    return refused("OWNER_LOAN_ACCOUNT_INVALID")
  if (loan["relation"] in RELATIONS_WITH_INSIDER) != bool(loan["related_to_party_id"]):
    return refused("OWNER_LOAN_RELATED_REQUIRED")
  if loan["related_to_party_id"] and loan["related_to_party_id"] == loan["party_id"]:
    return refused("OWNER_LOAN_RELATED_REQUIRED")
  if principal <= 0 or not 0 <= outstanding <= principal:
    return refused("OWNER_LOAN_OUTSTANDING_INVALID")
  if loan["maturity_date"] and loan["maturity_date"] < loan["start_date"]:
    return refused("BOLAGET_DATES_INVALID", "Förfallodagen kan inte ligga före startdagen.")
  if loan["repaid_on"] and loan["repaid_on"] < loan["start_date"]:
    return refused("BOLAGET_DATES_INVALID", "Återbetalningsdagen kan inte ligga före startdagen.")
  return None


async def _resolve_party_ref(ctx: OperationContext, ref: PartyRef) -> ResolvedParty:
  """The party a reference names, without creating it: an existing party id, a register person with exactly that name, or a company with
  that org number (the same lookups ensure_register_party makes before it creates). The dry run and the commit assess the same party this
  way."""
  party_id, org_number = ref.get("party_id"), ref.get("org_number")
  if party_id:
    party = (await people.load_register_parties(ctx.session, ctx.company_id, [party_id])).get(party_id)
    return {"party_id": party_id, "name": party["name"] if party else None, "kind": party["kind"] if party else "person"}
  name = js_trim(ref.get("name") or "")
  if org_number:
    found = await corporate_repository.parties_with_org_number(ctx.session, ctx.company_id, normalize_org_number(org_number) or "")
  else:
    found = await corporate_repository.people_named(ctx.session, ctx.company_id, name)
  return {
    "party_id": found[0] if len(found) == 1 else None,
    "name": name,
    "kind": "company" if org_number or ref.get("kind") == "company" else "person",
  }


def _loan_ban(assessment: LoanBanAssessment) -> LoanBanSummary:
  return {"status": assessment["status"], "exception": assessment["exception"], "special_list": assessment["special_list"]}


def _text(value: str | None) -> str | None:
  return js_trim(value or "") or None


def _columns(loan: Mapping[str, Any]) -> dict[str, Any]:
  """The columns a create and an update both write, from the loan's own (text) ids and dates."""
  return {
    **{key: loan[key] for key in ("relation", "relation_detail", "account", "principal", "outstanding", "interest_rate", "terms")},
    **{key: loan[key] for key in ("exception", "exception_note", "status", "note")},
    **{key: uuid_or_none(loan[key]) for key in ("related_to_party_id", "document_id")},
    **{key: date_or_none(loan[key]) for key in ("maturity_date", "repaid_on")},
  }


@owner_tax_operation
async def create_owner_loan(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """Register a loan or security (`input_` an OwnerLoanCreateBody with `party`, a PartyRef)."""
  ref, direction, kind = input_["party"], input_["direction"], input_.get("kind") or "loan"
  principal = round_ore(input_["principal"])
  outstanding = principal if input_.get("outstanding") is None else round_ore(input_["outstanding"])
  account = input_.get("account")
  if account is None and kind != "security":
    account = DEFAULT_LOAN_ACCOUNTS[direction]["short"]
  people.check_party_ref(ref, "motparten")
  loan = {
    "party_id": ref.get("party_id"),
    "kind": kind,
    "direction": direction,
    "relation": input_.get("relation") or "none",
    "account": account,
    "principal": principal,
    "outstanding": outstanding,
    "start_date": input_["start_date"],
    "exception": input_.get("exception") or "none",
    "status": "active",
    "repaid_on": None,
    **{key: input_.get(key) for key in ("related_to_party_id", "interest_rate", "maturity_date", "document_id")},
    **{key: _text(input_.get(key)) for key in ("relation_detail", "terms", "exception_note", "note")},
  }
  if failure := _check_shape(loan):
    return failure
  await people.assert_parties_in_company(ctx.session, ctx.company_id, [ref.get("party_id"), loan["related_to_party_id"]])

  party = await _resolve_party_ref(ctx, ref)
  (assessment,) = await assess_loans(ctx, [{**loan, "party_id": party["party_id"] or "", "party_kind": party["kind"]}])
  warnings = list(assessment["warnings"])
  if direction == "lends" and not party["party_id"] and loan["relation"] == "none":
    warnings.append(
      warning(
        "OWNER_LOAN_PARTY_UNKNOWN",
        "Motparten finns inte i aktieboken eller bland rollerna. Ange om personen är närstående till en aktieägare, styrelseledamot eller VD.",
        "The counterparty is not in the share register or the roles. State whether the person is related to a shareholder, board member or VD.",
      )
    )
  answered = {"kind": kind, "direction": direction, "account": account, "principal": principal, "outstanding": outstanding}
  if dry_run:
    preview = {
      "party": party,
      **answered,
      "interest_rate": loan["interest_rate"],
      "start_date": loan["start_date"],
      "loan_ban": _loan_ban(assessment),
      "warnings": [w["message_sv"] for w in warnings],
    }
    return OperationOutcome(ok=True, dry_run=True, preview=preview)

  party_id = party["party_id"] or await people.ensure_register_party(ctx, ref)
  owner_loan_id = await repository.insert_owner_loan(
    ctx.session,
    ctx.company_id,
    party_id=uuid_or_none(party_id),
    kind=kind,
    direction=direction,
    start_date=date_or_none(loan["start_date"]),
    created_by=ctx.user_id,
    **_columns(loan),
  )
  data = {"owner_loan_id": owner_loan_id, "party_id": party_id, **answered, "loan_ban": _loan_ban(assessment)}
  return OperationOutcome(ok=True, data=data, created=True, warnings=warnings)


def _patched(loan: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
  """The loan after `patch`: a field not sent keeps its value, None clears a nullable field."""
  after = dict(loan)
  for key in ("relation", "exception", "status"):
    after[key] = patch.get(key) or loan[key]
  for key in ("account", "interest_rate", "maturity_date", "document_id"):
    if key in patch:
      after[key] = patch[key]
  for key in ("relation_detail", "terms", "exception_note", "note"):
    if key in patch:
      after[key] = _text(patch[key])
  for key in ("principal", "outstanding"):
    if patch.get(key) is not None:
      after[key] = round_ore(patch[key])
  if "related_to_party_id" in patch:
    after["related_to_party_id"] = patch["related_to_party_id"]
  elif after["relation"] not in RELATIONS_WITH_INSIDER:
    after["related_to_party_id"] = None
  repaid = after["status"] == "repaid"
  after["repaid_on"] = (patch.get("repaid_on") or loan["repaid_on"]) if repaid else None
  if repaid:
    after["outstanding"] = Decimal(0)
  return after


@owner_tax_operation
async def update_owner_loan(ctx: OperationContext, patch: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """`patch`: an OwnerLoanUpdateBody with owner_loan_id; only the keys sent."""
  loan = await repository.owner_loan(ctx.session, ctx.company_id, patch["owner_loan_id"])
  if loan is None:
    return refused("OWNER_LOAN_NOT_FOUND")
  if loan["status"] == "cancelled":
    return refused("OWNER_LOAN_STATUS_INVALID")
  after = _patched(loan, patch)
  if after["status"] == "repaid" and not after["repaid_on"]:
    return refused("VALIDATION_ERROR", "Ange dagen då lånet återbetalades.")
  if failure := _check_shape(after):
    return failure
  if after["related_to_party_id"]:
    await people.assert_parties_in_company(ctx.session, ctx.company_id, [after["related_to_party_id"]])

  party = (await people.load_register_parties(ctx.session, ctx.company_id, [loan["party_id"]])).get(loan["party_id"])
  (assessment,) = await assess_loans(ctx, [{**after, "party_kind": party["kind"] if party else "person"}])
  warnings = assessment["warnings"] if after["status"] == "active" else []
  if dry_run:
    preview = {
      "owner_loan_id": loan["id"],
      "party": {"party_id": loan["party_id"], "name": party["name"] if party else None},
      "before": {key: loan[key] for key in ("status", "outstanding", "exception", "account")},
      "after": {key: after[key] for key in ("status", "outstanding", "exception", "account", "repaid_on")},
      "loan_ban": _loan_ban(assessment),
      "warnings": [w["message_sv"] for w in warnings],
    }
    return OperationOutcome(ok=True, dry_run=True, preview=preview)
  await repository.update_owner_loan(ctx.session, ctx.company_id, loan["id"], **_columns(after))
  data = {"owner_loan_id": loan["id"], "status": after["status"], "outstanding": after["outstanding"], "loan_ban": _loan_ban(assessment)}
  return OperationOutcome(ok=True, data=data, warnings=warnings)


async def _withholding_warnings(ctx: OperationContext, loan: Mapping[str, Any], year: int, interest: Decimal, tax: Decimal) -> list[dict[str, str]]:
  if loan["direction"] != "borrows" or interest <= 0:
    return []
  party = (await people.load_register_parties(ctx.session, ctx.company_id, [loan["party_id"]])).get(loan["party_id"])
  famans = await famans_for_year(ctx, year)
  expected = round_ore(interest * OWNER_INTEREST_WITHHOLDING)
  if not party or party["kind"] != "person" or not famans["famansforetag"] or tax == expected:
    return []
  return [
    warning(
      "KU20_WITHHOLDING_EXPECTED",
      f"Ett fåmansföretag gör skatteavdrag med 30 % på ränta till en delägare ({kr(expected)} kr på {kr(interest)} kr). " + "Kontrollera den avdragna skatten.",
      f"A close company withholds 30 % tax on interest to a shareholder ({kr(expected)} kr on {kr(interest)} kr). Check the tax withheld.",
    )
  ]


@owner_tax_operation
async def set_loan_interest(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """The interest of a loan for an inkomstår and the tax withheld on it (`input_` a LoanInterestBody with owner_loan_id)."""
  loan = await repository.owner_loan(ctx.session, ctx.company_id, input_["owner_loan_id"])
  if loan is None or loan["kind"] != "loan":
    return refused("OWNER_LOAN_NOT_FOUND")
  if loan["status"] == "cancelled":
    return refused("OWNER_LOAN_STATUS_INVALID")
  interest, tax = round_ore(input_["interest_amount"]), round_ore(input_.get("tax_withheld") or Decimal(0))
  if interest < 0 or not 0 <= tax <= interest:
    return refused("VALIDATION_ERROR", "Den avdragna skatten kan inte vara större än räntan.")

  year = input_["income_year"]
  warnings = await _withholding_warnings(ctx, loan, year, interest, tax)
  saved = {"owner_loan_id": loan["id"], "income_year": year, "interest_amount": interest, "tax_withheld": tax}
  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview={**saved, "warnings": [w["message_sv"] for w in warnings]})
  await repository.upsert_loan_interest(
    ctx.session,
    ctx.company_id,
    loan["id"],
    year,
    interest_amount=interest,
    tax_withheld=tax,
    note=_text(input_.get("note")),
    updated_by=ctx.user_id,
  )
  return OperationOutcome(ok=True, data=saved, warnings=warnings)
