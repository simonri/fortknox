"""Aktieägartillskott (K2 15.5-15.6, BFNAR 2016:10 as amended by 2025:2; port of src/lib/bolaget/capital/contributions.ts).

A tillskott, villkorat or ovillkorat, is booked to balanserat resultat when the utfästelse is received (K2 15.5): here on 2093
Erhållna aktieägartillskott, the BAS account in that group. Paid at once, the debit is the bank account; promised and not yet
paid, it is 1685 Kortfristiga fordringar hos delägare.

A villkorat tillskott may be repaid out of distributable equity when the stämma decides it (K2 15.6). The repayment (D 2093 / K
bank) is booked with a warning when no stämma decision is referenced, and is checked against fritt eget kapital as a warning: the
rule is the company's to apply, the register only says what it sees."""

import re
from collections.abc import Mapping
from datetime import date
from typing import Any

from sqlalchemy.exc import DBAPIError

from api.bookkeeping import settlement_account
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.rows import pg_error_message
from api.common.dates import today_iso_stockholm
from api.common.js_json import js_number
from api.common.zod import js_trim
from api.corporate import people
from api.corporate.capital import free_equity, postings, repository
from api.corporate.capital.types import CONTRIBUTION_RECEIVABLE_ACCOUNT, ContributionKind
from api.corporate.capital.values import date_or_none, uuid_or_none, warning
from api.corporate.people import PartyRef
from api.money import Number, round_ore, sum_ore, to_double

_COUNTER_ACCOUNT = re.compile(r"19[0-9][0-9]|1685")


async def load_contributions(ctx: OperationContext) -> list[dict[str, Any]]:
  return await repository.contributions(ctx.session, ctx.company_id)


def _refused(code: str, message_sv: str | None = None, details: Any = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, message_sv=message_sv, details=details)


def _kr(amount: Number | None) -> str:
  return "null" if amount is None else js_number(to_double(amount))


async def create_shareholder_contribution(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """`input_`: {holder (a PartyRef; ignored for a repayment, whose holder is the tillskott's), kind, promised_on (the utfästelse,
  or the payment day of a repayment), amount, conditional, repays_contribution_id, decided_on, decided_by, decision_id,
  document_id, counter_account (19xx, or 1685 for a tillskott promised and not yet paid), note}."""
  kind: ContributionKind = input_.get("kind") or "contribution"
  promised_on: str = input_["promised_on"]
  if promised_on > today_iso_stockholm():
    return _refused("BOLAGET_DATES_INVALID", "Datumet kan inte ligga i framtiden.")
  amount = round_ore(input_["amount"])
  if not amount > 0:
    return _refused("VALIDATION_ERROR", "Ange ett belopp över noll.")
  counter: str | None = input_.get("counter_account")
  if counter is None:
    counter = await settlement_account.resolve_primary_bank_account(ctx.session, ctx.company_id, ctx.log)
  if not _COUNTER_ACCOUNT.fullmatch(counter) or (kind == "repayment" and counter == CONTRIBUTION_RECEIVABLE_ACCOUNT):
    return _refused("VALIDATION_ERROR", "Ange ett bankkonto (19xx), eller 1685 för ett tillskott som utlovats men inte betalats.")
  warnings: list[dict[str, str]] = []
  party_ref: PartyRef = input_.get("holder") or {}
  conditional = input_.get("conditional") is True
  repays: str | None = None

  if kind == "repayment":
    repays = input_.get("repays_contribution_id")
    if not repays:
      return _refused("VALIDATION_ERROR", "Ange vilket villkorat tillskott som återbetalas.")
    every = await load_contributions(ctx)
    original = next((c for c in every if c["id"] == repays), None)
    if original is None or original["kind"] != "contribution" or original["status"] != "booked":
      return _refused("CONTRIBUTION_NOT_FOUND")
    if not original["conditional"]:
      return _refused("CONTRIBUTION_NOT_CONDITIONAL")
    repaid = sum_ore(c["amount"] for c in every if c["kind"] == "repayment" and c["repays_contribution_id"] == original["id"] and c["status"] == "booked")
    left = round_ore(original["amount"] - repaid)
    if amount > left:
      return _refused("CONTRIBUTION_REPAYMENT_EXCEEDS", f"Det återstår {_kr(left)} kr av tillskottet att återbetala.", {"left": left})
    party_ref = {"party_id": original["party_id"]}
    conditional = True
    stamma = input_.get("decided_by") in ("arsstamma", "extra_stamma")
    if not stamma or not (input_.get("decided_on") or input_.get("decision_id")):
      warnings.append(
        warning(
          "CONTRIBUTION_REPAYMENT_DECISION_MISSING",
          "Återbetalning av ett villkorat aktieägartillskott ska beslutas av bolagsstämman. Ange stämmans beslut.",
          "Repaying a conditional shareholder contribution needs a decision of the general meeting. Reference the decision.",
        )
      )
    check = await free_equity.check_free_equity(ctx.session, ctx.company_id, promised_on, amount)
    if check["exceeds"]:
      available = _kr(check["available"])
      warnings.append(
        warning(
          "CONTRIBUTION_REPAYMENT_EXCEEDS_FREE_EQUITY",
          f"Återbetalningen ({_kr(amount)} kr) överstiger det fria egna kapitalet som finns kvar ({available} kr). "
          + "En återbetalning får bara ske ur fritt eget kapital.",
          f"The repayment ({_kr(amount)} kr) exceeds the free equity left ({available} kr). It may only be made out of free equity.",
        )
      )
  else:
    people.check_party_ref(party_ref, "aktieägaren")
    if counter == CONTRIBUTION_RECEIVABLE_ACCOUNT:
      warnings.append(
        warning(
          "CONTRIBUTION_PROMISED",
          "Tillskottet bokförs som en fordran på aktieägaren (1685) tills det betalas.",
          "The contribution is booked as a receivable from the shareholder (1685) until paid.",
        )
      )

  lines = postings.contribution_repayment_lines(counter, amount) if kind == "repayment" else postings.contribution_lines(counter, amount, conditional)
  if dry_run:
    party_id = party_ref.get("party_id")
    name = party_ref.get("name")
    if party_id:
      party = (await people.load_register_parties(ctx.session, ctx.company_id, [party_id])).get(party_id)
      name = party["name"] if party else None
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "kind": kind,
        "holder": {"party_id": party_id, "name": name},
        "entry_date": promised_on,
        "amount": amount,
        "conditional": conditional,
        "lines": postings.preview_lines(lines),
        "warnings": [w["message_sv"] for w in warnings],
      },
    )

  holder_id = await people.ensure_register_party(ctx, party_ref)
  if kind == "repayment":
    description = "Återbetalning av villkorat aktieägartillskott"
  else:
    description = "Villkorat aktieägartillskott" if conditional else "Ovillkorat aktieägartillskott"
  entry_id = await postings.post_capital_entry(ctx, entry_date=promised_on, description=description, lines=lines, category="owner.transfer")
  try:
    async with ctx.session.begin_nested():
      contribution_id = await repository.insert_contribution(
        ctx.session,
        ctx.company_id,
        party_id=uuid_or_none(holder_id),
        kind=kind,
        repays_contribution_id=uuid_or_none(repays),
        promised_on=date.fromisoformat(promised_on),
        amount=amount,
        conditional=conditional,
        decided_on=date_or_none(input_.get("decided_on")),
        decided_by=input_.get("decided_by"),
        decision_id=uuid_or_none(input_.get("decision_id")),
        document_id=uuid_or_none(input_.get("document_id")),
        counter_account=counter,
        journal_entry_id=uuid_or_none(entry_id),
        status="booked",
        note=js_trim(input_.get("note") or "") or None,
        created_by=ctx.user_id,
      )
  except DBAPIError as e:
    ctx.log.error("[bolaget] contribution booked but not recorded", companyId=str(ctx.company_id), entryId=entry_id, error=pg_error_message(e))  # noqa: TRY400 - the TS log.error, no traceback
    return OperationOutcome(ok=False, code="CONTRIBUTION_RECORD_FAILED", partial_posted_ids={"journal_entry_id": entry_id})
  data = {"shareholder_contribution_id": contribution_id, "kind": kind, "party_id": holder_id, "amount": amount, "journal_entry_id": entry_id}
  return OperationOutcome(ok=True, data=data, created=True, warnings=warnings)
