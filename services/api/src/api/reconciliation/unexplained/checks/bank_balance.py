"""The bank check: what the bank reports for each bank account against the booked balance of the account it books on, on
the day the bank reported it (port of src/lib/unexplained/checks/bank-balance.ts).

The bank's side is the booked balance the last PSD2 balance refresh stored on the cash account (cash_accounts.balance),
dated by the bank's own day for it when the bank gave one, else by the fetch (bank_balance_day): the figure the
reconciliation page prints as "Banken visar". The ledger side is the balance sheet's figure for that account at the end
of that day. Comparing on the bank's own date keeps a balance fetched days ago, or a close of yesterday, from showing
every later verifikat as a difference.

Basis: 1930 Företagskonto (every bank account) is reconciled against the bank statement, Phase 1 of the bokslut
(swedish-year-end-closing).

The explanation lists the bank's transactions on that account up to that day that have no verifikat (open_bank_rows,
the one definition behind every "unbooked" figure): money the bank has moved and the books have not. What they do not
cover is the residual. The accounts are read one after another: they share the request's session.
"""

# ruff: noqa: E501 - the user-visible and agent-visible sentences are kept on one line, verbatim from the TS

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from api.cash_accounts.invoice_payee import is_bank_cash_account
from api.cash_accounts.twins import superseded_twins
from api.common.handles import to_handle
from api.money import round_ore
from api.reconciliation import db
from api.reconciliation.bank_balance_check import bank_balance_day, booked_balances_at
from api.reconciliation.unexplained.shared import cannot_check, company_facts, js_amount, kronor, no_fiscal_period, source_failed, status_for, sum_ore
from api.reconciliation.unexplained.types import (
  CheckBreakdown,
  CheckContext,
  CheckDefinition,
  CheckItem,
  CheckNextAction,
  CheckRun,
  CheckSide,
  CheckSource,
  CheckSubject,
)
from api.reports.measures.explain import ties_out
from api.reports.measures.params import fiscal_period_containing

TOLERANCE = Decimal("0.005")

# Explanation rows read per account before the list stops and says so.
MAX_UNBOOKED_ROWS = 2000

BANK_SOURCE: CheckSource = {
  "report": "Bankens rapporterade saldo (kontoregistret, senaste saldohämtningen)",
  "v1_path": "/cash-accounts",
  "mcp_tool": "gnubok_list_cash_accounts",
  "screen": "/reconciliation",
}

LEDGER_SOURCE: CheckSource = {
  "report": "Balansräkning, bankkontots rad per dagen banken rapporterade saldot",
  "v1_path": "/reports/balance-sheet",
  "mcp_tool": "gnubok_get_balance_sheet",
  "screen": "/reports/balance-sheet",
}


@dataclass(frozen=True, slots=True)
class BankSource:
  cash_account_id: str
  account: str
  reported: Decimal
  booked: Decimal


def _subject_of(row: dict[str, Any]) -> CheckSubject:
  return {
    "kind": "bank_account",
    "cash_account_id": row["id"],
    "handle": to_handle("cash_account", row["id"]),
    "account_number": row["ledger_account"],
    "name": row["name"] if row["name"] is not None else f"Bankkonto {row['ledger_account']}",
  }


def _sides_of(reported: Decimal | None, booked: Decimal | None, account: str) -> list[CheckSide]:
  return [
    {"key": "bank", "label_sv": "Saldo enligt banken", "label_en": "Balance according to the bank", "amount": reported, "source": BANK_SOURCE},
    {"key": "ledger", "label_sv": f"Bokfört saldo på {account}", "label_en": f"Booked balance on {account}", "amount": booked, "source": LEDGER_SOURCE},
  ]


async def _bank_rows(ctx: CheckContext) -> list[dict[str, Any]]:
  found = await db.rows(
    ctx.session,
    """
    SELECT id, name, ledger_account, currency, iban, is_primary, created_at, balance, balance_updated_at, balance_reference
    FROM cash_accounts WHERE company_id = CAST(:c AS uuid) AND enabled = true ORDER BY ledger_account
    """,
    {"c": ctx.company_id},
  )
  # A reconnect duplicate is a copy of the same bank account, not a second balance.
  banks = [row for row in found if is_bank_cash_account(row)]
  twins = await superseded_twins(ctx.session, ctx.company_id, banks)
  return [row for row in banks if row["id"] not in twins]


async def _run(ctx: CheckContext) -> list[CheckRun[BankSource]]:
  company: CheckSubject = {"kind": "company"}
  try:
    async with ctx.session.begin_nested():
      ledger_currency = (await company_facts(ctx)).ledger_currency
      rows = await _bank_rows(ctx)
  except Exception as err:
    return [cannot_check(company, ctx.today, source_failed("bank_balance_vs_bank", "Kontoregistret", err))]
  if not rows:
    return [
      cannot_check(
        company,
        ctx.today,
        {
          "code": "NO_BANK_BALANCE",
          "message_sv": "Bolaget har inget bankkonto i kontoregistret, så det finns inget banksaldo att jämföra med.",
          "message_en": "The company has no bank account in its cash account register, so there is no bank balance to compare with.",
        },
      )
    ]

  per_ledger_account: dict[str, int] = {}
  for row in rows:
    per_ledger_account[row["ledger_account"]] = per_ledger_account.get(row["ledger_account"], 0) + 1
  balances: dict[tuple[str, str], dict[str, Decimal]] = {}

  async def balance_at(fiscal_period_id: str, on: str) -> dict[str, Decimal]:
    key = (fiscal_period_id, on)
    if key not in balances:
      balances[key] = await booked_balances_at(ctx.session, ctx.company_id, fiscal_period_id, on)
    return balances[key]

  async def check(row: dict[str, Any]) -> CheckRun[BankSource]:
    subject = _subject_of(row)
    account = row["ledger_account"]
    if per_ledger_account[account] > 1:
      return cannot_check(
        subject,
        ctx.today,
        {
          "code": "SHARED_LEDGER_ACCOUNT",
          "message_sv": f"Flera bankkonton bokförs på {account}, så kontots saldo kan inte jämföras med ett enskilt banksaldo. Ge varje bankkonto ett eget bokföringskonto.",
          "message_en": f"Several bank accounts book on {account}, so its balance cannot be compared with one bank balance. Give each bank account its own ledger account.",
          "details": {"account_number": account},
        },
      )
    if not ledger_currency or row["currency"] != ledger_currency:
      return cannot_check(
        subject,
        ctx.today,
        {
          "code": "FOREIGN_CURRENCY_ACCOUNT",
          "message_sv": f"Kontot förs i {row['currency']} och bokföringen i {ledger_currency if ledger_currency is not None else 'okänd valuta'}, så saldona är inte jämförbara.",
          "message_en": f"The account is kept in {row['currency']} and the ledger in {ledger_currency if ledger_currency is not None else 'an unknown currency'}, so the balances are not comparable.",
          "details": {"currency": row["currency"], "ledger_currency": ledger_currency},
        },
      )
    if row["balance"] is None or row["balance_updated_at"] is None:
      return cannot_check(
        subject,
        ctx.today,
        {
          "code": "NO_BANK_BALANCE",
          "message_sv": f"Banken har inte rapporterat något saldo för {subject['name']}. Koppla kontot till banken, eller stäm av mot kontoutdraget.",
          "message_en": "The bank has reported no balance for this account. Connect it to the bank, or reconcile against the bank statement.",
        },
      )
    reported = round_ore(row["balance"])
    as_of, balance_type = bank_balance_day(row["balance_updated_at"], row["balance_reference"])
    try:
      async with ctx.session.begin_nested():
        period = await fiscal_period_containing(ctx.session, ctx.company_id, as_of)
        if period is None:
          return cannot_check(subject, as_of, no_fiscal_period(as_of), _sides_of(reported, None, account))
        booked = (await balance_at(period["id"], as_of)).get(account, Decimal(0))
    except Exception as err:
      return cannot_check(subject, as_of, source_failed("bank_balance_vs_bank", "Balansräkningen", err))
    difference = round_ore(reported - booked)
    status = status_for(difference, TOLERANCE)
    return {
      "subject": subject,
      "status": status,
      "difference": difference,
      "as_of": as_of,
      "summary_sv": f"Bokfört saldo på {account} stämmer med bankens saldo {as_of}."
      if status == "ok"
      else f"Banken visade {kronor(reported)} {as_of} men {account} har {kronor(booked)} bokfört: differens {kronor(difference)}.",
      "sides": _sides_of(reported, booked, account),
      "refusal": None,
      "facts": {"balance_fetched_at": row["balance_updated_at"], "balance_type": balance_type},
      "source": BankSource(row["id"], account, reported, booked),
    }

  return [await check(row) for row in rows]


async def _explain(ctx: CheckContext, run: CheckRun[BankSource]) -> CheckBreakdown:
  source, difference = run["source"], run["difference"]
  if source is None or difference is None:
    return {"parts": [], "items": [], "residual": None, "reconciles": False}
  rows = await db.rows(
    ctx.session,
    """
    SELECT id, date, description, amount, currency FROM open_bank_rows
    WHERE company_id = CAST(:c AS uuid) AND cash_account_id = CAST(:ca AS uuid) AND date <= CAST(CAST(:on AS text) AS date)
    ORDER BY date, id LIMIT :max
    """,
    {"c": ctx.company_id, "ca": source.cash_account_id, "on": run["as_of"], "max": MAX_UNBOOKED_ROWS},
  )
  items: list[CheckItem] = []
  for row in rows:
    item: CheckItem = {
      "part": "unbooked_transactions",
      "item_type": "transaction",
      "transaction_id": row["id"],
      "handle": to_handle("transaction", row["id"]),
      "date": row["date"],
      "label": row["description"] or "Banktransaktion",
      # In the bank's balance, not in the books: it counts as it moved the bank.
      "amount": round_ore(db.num(row["amount"])),
    }
    if row["currency"]:
      item["currency"] = row["currency"]
    items.append(item)
  explained = sum_ore(i["amount"] for i in items)
  residual = round_ore(difference - explained)
  reconciles = ties_out(explained, difference, len(items) + 1)
  notes: list[str] = []
  if len(rows) >= MAX_UNBOOKED_ROWS:
    notes.append(f"Only the first {MAX_UNBOOKED_ROWS} unbooked transactions were read.")
  if not reconciles:
    notes.append(
      f"Unbooked bank transactions explain {js_amount(explained)} of {js_amount(difference)}. The residual is usually a verifikat on {source.account} with no bank transaction behind it (booked twice, or on the wrong account), a verifikat dated that day for a payment the bank had not booked when it reported the balance, an opening balance that differs from the bank's balance when its history starts (bank.opening_difference there), or bank transactions the feed has not delivered: gnubok_get_reconciliation_status with account_key bank:{source.cash_account_id} lists both sides."
    )
  breakdown: CheckBreakdown = {
    "parts": [
      {
        "key": "unbooked_transactions",
        "label_sv": f"Banktransaktioner utan verifikat till och med {run['as_of']}",
        "label_en": f"Bank transactions without a verifikat through {run['as_of']}",
        "amount": explained,
        "count": len(items),
      }
    ],
    "items": items,
    "residual": residual,
    "reconciles": reconciles,
  }
  if notes:
    breakdown["note"] = " ".join(notes)
  if not reconciles:
    # Booking the unbooked rows cannot close a residual, so the step is the account's reconciliation, not the
    # uncategorized list (crm#1310).
    next_action: CheckNextAction = {
      "message_sv": "Banktransaktionerna utan verifikat förklarar inte hela differensen. Gå igenom avstämningen för kontot: den visar båda sidorna, och bank.opening_difference visar om resten redan finns i ingående balansen eller i verifikat före bankens historik.",
      "tool": "gnubok_get_reconciliation_status",
      "arguments": {"account_key": f"bank:{source.cash_account_id}"},
      "screen": "/reconciliation",
    }
    breakdown["next_action"] = next_action
  return breakdown


BANK_BALANCE_VS_BANK: CheckDefinition[BankSource] = CheckDefinition(
  id="bank_balance_vs_bank",
  name_sv="Bokfört banksaldo mot bankens saldo",
  name_en="Booked bank balance against the bank's balance",
  definition="Per bank account in the cash account register (giro and bank accounts; a reconnect duplicate counted once): the booked balance the bank reported at its last balance refresh (cash_accounts.balance) minus the booked balance (debit minus credit) of the ledger account the bank account books on, at the end of the bank's day for that balance (the day the bank gave with it, else the Stockholm day of the refresh), read as the balance sheet reads it. Zero means the books hold exactly what the bank held that day. Accounts without a reported balance, in another currency than the ledger, or sharing a ledger account cannot be checked.",
  definition_sv="Per bankkonto i kontoregistret: saldot banken rapporterade vid senaste saldohämtningen minus bokfört saldo (debet minus kredit) på kontot bankkontot bokförs på, vid slutet av bankens dag för saldot (den dag banken angav, annars dagen saldot hämtades), så som balansräkningen läser det. Noll betyder att bokföringen har exakt det banken hade den dagen. Konton utan saldo från banken, i annan valuta än bokföringen eller som delar bokföringskonto kan inte kontrolleras.",
  basis="Bank accounts (1920 Plusgiro, 1930 Företagskonto) are reconciled against the bank statement, Phase 1 of the bokslut (swedish-year-end-closing). A bank movement that is not booked also breaks BFL 5 kap. 2 § timing once it is old enough (see unbooked_bank_lines_overdue).",
  unit="SEK",
  tolerance=TOLERANCE,
  subject_kind="bank_account",
  compares=(BANK_SOURCE, LEDGER_SOURCE),
  next_action={
    "message_sv": "Bokför banktransaktionerna utan verifikat som förklaringen listar, och gå igenom avstämningen för kontot om en rest återstår.",
    "tool": "gnubok_list_uncategorized_transactions",
    "screen": "/reconciliation",
  },
  run=_run,
  explain=_explain,
)
