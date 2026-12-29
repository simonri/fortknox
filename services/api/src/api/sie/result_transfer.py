"""Last year's result, moved the way the file's #IB moves it (port of src/lib/import/sie-result-transfer.ts).

A year imported on top of the year before opens on that year's closing balance (api.sie.continuity), with last year's
result still on the result account (aktiebolag 2099): nothing moves it at the year shift unless the file holds a verifikat
that does. Many programs move it in the next year's #IB instead, onto 2098 or straight onto 2091, so the books differed
from the file on those two accounts year after year, and the year-end close refused to run until the move was booked by
hand.

When that move is all the opening balance differs from the file's #IB by, the import books it: the year-end's own omföring
(plan_result_appropriation), dated the year's first day, onto the account the file's #IB uses. The amount must be the one
the year-end would move. Anything else is not explained by the omföring, so nothing is booked and the difference stays the
warning it was (continuity_notices).

The verifikat is the omföring's own, as the close's is: an undo of the import leaves it, and the next import of the year
finds it and books none."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import result_appropriation
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.entry_lines import fetch_entry_lines
from api.bookkeeping.result_appropriation import ResultAppropriationTarget
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.format import format_currency
from api.companies.entity_type import resolve_company_entity_type, result_closing_accounts, retained_result_account
from api.money import equal_ore, is_zero_ore, round_ore
from api.sie.continuity import OpeningBalanceDifference
from api.sie.notices import ImportNotice, make_notice

log = structlog.get_logger("sie-result-transfer")


@dataclass(frozen=True, slots=True)
class ResultAccounts:
  """The form's accounts the omföring moves between."""

  result: str
  """Årets resultat (aktiebolag 2099)."""
  carry: str
  """Where the close carries it (aktiebolag 2098)."""
  retained: str
  """Balanserat resultat (aktiebolag 2091)."""


@dataclass(frozen=True, slots=True)
class FileResultTransfer:
  """The omföring the file's #IB has made: where to, and what moves off the result account."""

  to: ResultAppropriationTarget
  account: str
  net: Decimal
  """Credit-positive, as the year-end plan states it: a profit moved off is > 0."""


def file_result_transfer(differences: Sequence[OpeningBalanceDifference], accounts: ResultAccounts) -> FileResultTransfer | None:
  """fileResultTransfer: the omföring the file's #IB has made and the books have not, read off the opening-balance
  differences: exactly two accounts differ, the result account and the carry or balanserat resultat account, by the same
  amount the opposite way. None for any other set."""
  if len(differences) != 2:
    return None
  result = next((row for row in differences if row["account"] == accounts.result), None)
  other = next((row for row in differences if row["account"] != accounts.result), None)
  if result is None or other is None:
    return None
  to: ResultAppropriationTarget
  if other["account"] == accounts.carry:
    to = "carry"
  elif other["account"] == accounts.retained:
    to = "retained"
  else:
    return None
  if not is_zero_ore(round_ore(result["difference"] + other["difference"])):
    return None
  # Books minus file, debit-positive: a profit the books still carry is a credit the file no longer has there, a negative
  # difference.
  return FileResultTransfer(to=to, account=other["account"], net=round_ore(-result["difference"]))


@dataclass(slots=True)
class _BookedOmforing:
  id: str
  voucher: str
  date: str
  net: dict[str, Decimal] = field(default_factory=dict)
  """Credit-positive balance per account."""


async def _booked_omforingar(session: AsyncSession, company_id: UUID, period_id: UUID) -> list[_BookedOmforing]:
  """The period's live omföringar (source_type result_appropriation), with their lines."""
  lines = await fetch_entry_lines(
    session,
    line_columns="journal_entry_id, account_number, debit_amount, credit_amount",
    entry_columns="id, voucher_series, voucher_number, entry_date",
    filter_entries=lambda q: (
      q.eq("company_id", company_id).eq("fiscal_period_id", period_id).eq("source_type", "result_appropriation").eq("status", "posted")
    ),
  )
  by_entry: dict[str, _BookedOmforing] = {}
  for line in lines:
    entry, account = line["journal_entries"], line["account_number"]
    booked = by_entry.setdefault(
      str(line["journal_entry_id"]), _BookedOmforing(id=str(line["journal_entry_id"]), voucher=format_voucher(entry), date=str(entry["entry_date"]))
    )
    booked.net[account] = round_ore(booked.net.get(account, Decimal(0)) + Decimal(str(line["credit_amount"])) - Decimal(str(line["debit_amount"])))
  return list(by_entry.values())


def _moves_as_file(booked: _BookedOmforing, result_account: str, file: FileResultTransfer) -> bool:
  """Whether a booked omföring moves exactly what the file's #IB moved, and nothing else."""
  zero = Decimal(0)
  return (
    len(booked.net) == 2 and equal_ore(booked.net.get(result_account, zero), -file.net) and equal_ore(booked.net.get(file.account, zero), file.net)
  )


async def book_file_result_transfer(
  session: AsyncSession,
  *,
  company_id: UUID,
  fiscal_period_id: UUID,
  user_id: UUID,
  actor: CommitActor | None,
  differences: Sequence[OpeningBalanceDifference],
) -> dict[str, Any] | None:
  """bookFileResultTransfer: `{entryId, voucher, date, from, to, amount}` of the omföring that explains the opening balance
  against the file's #IB, booked now, or found when the year already has it (an earlier attempt of this import, an earlier
  import of the year, the close). None when the differences are not that omföring, when the year-end would move another
  amount, or for a form that carries no result forward (enskild firma).

  The verifikat is booked for `actor`, the one that submitted the import, as the import's own verifikat are. Never raises:
  the import is complete without it, so a failure costs the omföring (an alert) and the differences stay the warning."""
  # The omföring differs on exactly two accounts: read nothing for any other set.
  if len(differences) != 2:
    return None
  try:
    async with session.begin_nested():
      return await _book(session, company_id, fiscal_period_id, user_id, actor, differences)
  except Exception:
    log.exception(
      "SIE import: the omföring of last year's result was not booked; the opening balance stays a warning",
      alert=True,
      companyId=str(company_id),
      fiscalPeriodId=str(fiscal_period_id),
    )
    return None


async def _book(
  session: AsyncSession, company_id: UUID, period_id: UUID, user_id: UUID, actor: CommitActor | None, differences: Sequence[OpeningBalanceDifference]
) -> dict[str, Any] | None:
  entity_type = await resolve_company_entity_type(session, company_id)
  accounts = result_closing_accounts(entity_type)
  closing, carry = accounts["closing"], accounts["priorYearCarry"]
  if closing is None or not carry:
    return None
  file = file_result_transfer(differences, ResultAccounts(result=closing, carry=carry, retained=retained_result_account(entity_type)))
  if file is None:
    return None
  moved = {"from": closing, "to": file.account, "amount": round_ore(abs(file.net))}

  booked = await _booked_omforingar(session, company_id, period_id)
  if booked:
    same = next((entry for entry in booked if _moves_as_file(entry, closing, file)), None)
    return {"entryId": same.id, "voucher": same.voucher, "date": same.date, **moved} if same else None

  # The year-end's plan decides the amount, from the books: what the file moved must be exactly that, between the same two
  # accounts.
  plan = await result_appropriation.plan_result_appropriation(session, company_id, str(period_id), to=file.to)
  if plan is None or not equal_ore(plan.net, file.net) or plan.result_account != closing or plan.prior_result_account != file.account:
    return None

  async def post() -> dict[str, Any]:
    return await result_appropriation.post_result_appropriation(session, company_id, user_id, plan)

  entry = await (run_with_actor(actor, post) if actor else post())
  return {"entryId": str(entry["id"]), "voucher": format_voucher(entry), "date": plan.period_start, **moved}


def result_transfer_notice(transfer: Mapping[str, Any]) -> tuple[str, ImportNotice]:
  """resultTransferNotice: the import result's sentence and its structured twin for the omföring."""
  amount = format_currency(transfer["amount"], "SEK", minimum_fraction_digits=2)
  told = (
    f"Föregående års resultat, {amount}, är omfört från konto {transfer['from']} till {transfer['to']} med "
    + f"verifikation {transfer['voucher']} den {transfer['date']}, så att kontona stämmer med filens ingående balans."
  )
  params: dict[str, str | int | float] = {"amount": amount, **{key: transfer[key] for key in ("from", "to", "voucher", "date")}}
  return told, make_notice("sie_result_transferred", "info", params)
