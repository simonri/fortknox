"""The verifikat of the capital events, as lines, and the one way they are posted (port of src/lib/bolaget/capital/postings.ts):
through the posting port, so the engine draws the voucher number and the balance trigger, the period lock and the lock date
apply. Nothing here writes a journal table.

  Utdelning, decision (stämma day):   D 2098 or 2091 / K 2898
  Utdelning, payout:                  D 2898 / K bank
  Aktieägartillskott (K2 15.5):       D bank (or 1685 while promised) / K 2093
  Återbetalning villkorat tillskott:  D 2093 / K bank
  Nyemission, payment:                D bank / K 2082 (kvotvärde) + K 2097 (överkurs)
  Nyemission, registration (13:29):   D 2082 / K 2081
  Fondemission, registration (12:10): D the fund (2091, 2097, 2086, 2085) / K 2081
  Minskning, registration (20:20):    D 2081 / K 2091 (loss cover, free fund) or 2890 (repayment)
"""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any, Literal, TypedDict

from api.bookkeeping import engine, posting_port
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.line_balance import line_balance
from api.bookkeeping.mapping_version import mapping_version
from api.bookkeeping.posting_types import BusinessEventDraft
from api.corporate.capital.types import (
  CONTRIBUTION_ACCOUNT,
  DIVIDEND_LIABILITY_ACCOUNT,
  SHARE_CAPITAL_ACCOUNT,
  SHARE_PREMIUM_ACCOUNT,
  UNREGISTERED_SHARE_CAPITAL_ACCOUNT,
)
from api.money import Number, round_ore, sum_ore


class CapitalLine(TypedDict):
  account_number: str
  debit_amount: Decimal
  credit_amount: Decimal
  line_description: str


def _debit(account: str, amount: Number, description: str) -> CapitalLine:
  return {"account_number": account, "debit_amount": round_ore(amount), "credit_amount": Decimal(0), "line_description": description}


def _credit(account: str, amount: Number, description: str) -> CapitalLine:
  return {"account_number": account, "debit_amount": Decimal(0), "credit_amount": round_ore(amount), "line_description": description}


def dividend_decision_lines(source_account: str, total: Number) -> list[CapitalLine]:
  return [_debit(source_account, total, "Beslutad utdelning"), _credit(DIVIDEND_LIABILITY_ACCOUNT, total, "Outtagen vinstutdelning")]


def dividend_payout_lines(bank_account: str, total: Number) -> list[CapitalLine]:
  return [_debit(DIVIDEND_LIABILITY_ACCOUNT, total, "Utbetald utdelning"), _credit(bank_account, total, "Utbetald utdelning")]


def contribution_lines(counter_account: str, amount: Number, conditional: bool) -> list[CapitalLine]:
  text = "Villkorat aktieägartillskott" if conditional else "Ovillkorat aktieägartillskott"
  return [_debit(counter_account, amount, text), _credit(CONTRIBUTION_ACCOUNT, amount, text)]


def contribution_repayment_lines(bank_account: str, amount: Number) -> list[CapitalLine]:
  text = "Återbetalning av villkorat aktieägartillskott"
  return [_debit(CONTRIBUTION_ACCOUNT, amount, text), _credit(bank_account, amount, text)]


def nyemission_payment_lines(bank_account: str, share_capital: Number, premium: Number) -> list[CapitalLine]:
  lines = [
    _debit(bank_account, sum_ore([share_capital, premium]), "Inbetalning nyemission"),
    _credit(UNREGISTERED_SHARE_CAPITAL_ACCOUNT, share_capital, "Ej registrerat aktiekapital"),
  ]
  if round_ore(premium) > 0:
    lines.append(_credit(SHARE_PREMIUM_ACCOUNT, premium, "Överkurs vid nyemission"))
  return lines


def nyemission_registration_lines(share_capital: Number) -> list[CapitalLine]:
  text = "Nyemission registrerad"
  return [_debit(UNREGISTERED_SHARE_CAPITAL_ACCOUNT, share_capital, text), _credit(SHARE_CAPITAL_ACCOUNT, share_capital, text)]


def fondemission_lines(source_account: str, share_capital: Number) -> list[CapitalLine]:
  return [_debit(source_account, share_capital, "Fondemission"), _credit(SHARE_CAPITAL_ACCOUNT, share_capital, "Fondemission")]


def minskning_lines(target_account: str, share_capital: Number) -> list[CapitalLine]:
  text = "Minskning av aktiekapitalet"
  return [_debit(SHARE_CAPITAL_ACCOUNT, share_capital, text), _credit(target_account, share_capital, text)]


def lines_balance(lines: Sequence[CapitalLine]) -> bool:
  """Whether lines balance with both sides above zero (CLAUDE.md hard rule 3)."""
  return line_balance([dict(line) for line in lines]).balanced


def preview_lines(lines: Sequence[CapitalLine]) -> list[dict[str, Any]]:
  """The lines as a dry run shows them."""
  return [{"account_number": line["account_number"], "debit": line["debit_amount"], "credit": line["credit_amount"]} for line in lines]


class CapitalPostingPeriodError(Exception):
  code = "CAPITAL_NO_OPEN_PERIOD"

  def __init__(self, entry_date: str) -> None:
    self.entry_date = entry_date
    super().__init__(f"Det finns inget öppet räkenskapsår för {entry_date}. Lägg upp räkenskapsåret eller välj ett annat datum.")


def capital_business_event(
  *, entry_date: str, lines: Sequence[CapitalLine], category: Literal["owner.transfer"] | None, pending_operation_id: str | None = None
) -> BusinessEventDraft:
  """`category`: an owner transfer (dividend, tillskott), or None for a change of capital."""
  amount = sum_ore(line["debit_amount"] for line in lines)
  return {
    "kind": "ledger.manual",
    "category": category,
    "occurredOn": entry_date,
    "subject": None,
    "currency": "SEK",
    "amount": amount,
    "amountSek": amount,
    "pendingOperationId": pending_operation_id,
    "mappingVersion": mapping_version("capitalEvents"),
    "jurisdiction": "SE",
  }


async def post_capital_entry(
  ctx: OperationContext, *, entry_date: str, description: str, lines: Sequence[CapitalLine], category: Literal["owner.transfer"] | None
) -> str:
  """Post one capital verifikat; its id. The engine refuses an unbalanced entry, a closed or locked period and a date behind the
  lock date: that refusal is raised as the engine's own error, never worked around."""
  if not lines_balance(lines):
    raise ValueError("capital posting does not balance")
  fiscal_period_id = await engine.find_fiscal_period(ctx.session, ctx.company_id, entry_date)
  if not fiscal_period_id:
    raise CapitalPostingPeriodError(entry_date)
  pending_operation_id = getattr(ctx, "pending_operation_id", None)
  entry = await posting_port.post_journal_entry(
    ctx.session,
    ctx.company_id,
    ctx.user_id,
    event=lambda: capital_business_event(entry_date=entry_date, lines=lines, category=category, pending_operation_id=pending_operation_id),
    input_={
      "fiscal_period_id": fiscal_period_id,
      "entry_date": entry_date,
      "description": description,
      "source_type": "manual",
      "lines": [dict(line) for line in lines],
    },
  )
  return str(entry["id"])
