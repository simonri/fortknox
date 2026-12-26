"""Choosing the skattekonto's ledger account (PH 175): read the choice, change it, and draft the one-off transfer when lines already sit
on the old account (src/lib/skatteverket/skattekonto-account-service.ts).

Changing the account moves nothing in the ledger. Posted verifikat stay on the account they were booked on (BFL 5 kap. 5 §); from the
change on, booking, matching and the reconciliation read the new account. A balance left on the old one is offered as a draft verifikat
the user reviews and posts, never posted here.

The choice is a company setting, so owners and admins only; the draft is an ordinary draft verifikat (any non-viewer)."""

from dataclasses import replace
from decimal import Decimal
from typing import Any

from api.accounts.account_balance import account_balance_through
from api.accounts.bas_reference import get_bas_reference
from api.accounts.chart_of_accounts_service import activate_accounts, create_account
from api.accounts.ops import LedgerOperationContext, OperationOutcome, attempt, failure
from api.agent import commit_scope
from api.agent import service as operations
from api.bookkeeping import engine, posting_port
from api.common.dates import today_iso_stockholm
from api.companies.entity_type import resolve_company_entity_type
from api.companies.settings_writer import write_company_settings
from api.money import round_ore
from api.parties.register import json_number
from api.skatteverket.service import resolve_skattekonto_account
from api.skatteverket.skattekonto_account import (
  SKATTEKONTO_EQUITY_ACCOUNT_NAME,
  SKATTEKONTO_LEDGER_ACCOUNTS,
  derive_skattekonto_account_from_books,
  skattekonto_account_choices,
)

ADMIN_MESSAGE = "Bara företagets ägare eller en administratör kan ändra skattekontots konto."


async def _read_state(ctx: LedgerOperationContext, as_of: str) -> OperationOutcome:
  """The state with Decimal balances; `_answered` makes it the JSON the doors answer."""
  session, company_id = ctx.session, ctx.company_id
  settings = await attempt(session, "SELECT entity_type, skattekonto_account FROM company_settings WHERE company_id = :c", {"c": company_id})
  if settings.error is not None:
    return failure("UNKNOWN_ERROR", error=settings.error)
  row = settings.first or {}
  entity_type = await resolve_company_entity_type(session, company_id, row.get("entity_type"))
  choices = skattekonto_account_choices(entity_type)
  account = await resolve_skattekonto_account(session, company_id)
  books_suggest = await derive_skattekonto_account_from_books(session, company_id)
  balances = []
  for candidate in choices:
    balance = await account_balance_through(session, company_id, candidate, as_of)
    if balance is None:
      return failure("UNKNOWN_ERROR", message_sv=f"Kunde inte läsa saldot på konto {candidate}.")
    balances.append({"account": candidate, "balance": balance})
  stored = row.get("skattekonto_account")
  return OperationOutcome(
    ok=True,
    data={
      "entity_type": str(entity_type),
      # What every skattekonto reader uses now.
      "account": account,
      # The stored choice; None when the company has not chosen (it then runs 1630).
      "chosen": stored if stored in SKATTEKONTO_LEDGER_ACCOUNTS else None,
      "choices": choices,
      "books_suggest": books_suggest,
      "as_of": as_of,
      # Debit minus credit through `as_of`, from the latest ingående balans on: the huvudbok figure.
      "balances": balances,
    },
  )


def _answered(state: dict[str, Any]) -> dict[str, Any]:
  return {**state, "balances": [{**row, "balance": json_number(row["balance"])} for row in state["balances"]]}


def _balance_on(state: dict[str, Any], account: str) -> Decimal:
  return next((row["balance"] for row in state["balances"] if row["account"] == account), Decimal(0))


async def get_skattekonto_account_state(ctx: LedgerOperationContext, *, as_of: str | None = None) -> OperationOutcome:
  state = await _read_state(ctx, as_of or today_iso_stockholm())
  return replace(state, data=_answered(state.data)) if state.ok else state


async def _ensure_chart_account(ctx: LedgerOperationContext, account: str) -> OperationOutcome | None:
  """The account in the company's chart, active, or the failure. 1630 is BAS 2026; 2012 belongs to the BAS K1 chart, so it is created
  with the K1 name, as eget kapital, on the NE-bilaga position of the other 201x accounts."""
  activated = await activate_accounts(ctx, [account])
  if not activated.ok:
    return activated
  if account not in activated.data["unknown"]:
    return None
  reference = get_bas_reference("2013")
  created = await create_account(
    ctx,
    {
      "account_number": account,
      "account_name": SKATTEKONTO_EQUITY_ACCOUNT_NAME,
      "account_type": "equity",
      "normal_balance": "debit",
      # Same NE-bilaga line (B10) as the other enskild firma equity accounts.
      "sru_code": reference["sru_code"] if reference else None,
      "description": "Skattekontot hos Skatteverket i en enskild firma som för det i eget kapital (BAS K1). Firman delar skattekontot med ägaren.",
      "plan_type": "k1",
    },
  )
  return created if not created.ok and created.code != "ACCOUNT_EXISTS" else None


async def set_skattekonto_account(ctx: LedgerOperationContext, account: str, *, dry_run: bool = False) -> OperationOutcome:
  """Store the choice: 2012 only for a form that allows it (an enskild firma). The account is added to the chart (or reactivated) so
  booking on it cannot fail on a missing account. Nothing in the ledger moves: `left_on_previous` is what a transfer would move, None
  when that is nothing."""
  assert ctx.user_id is not None
  denied = await operations.require_company_admin(ctx.session, ctx.user_id, ctx.company_id, ADMIN_MESSAGE)
  if denied is not None:
    return denied
  if account not in SKATTEKONTO_LEDGER_ACCOUNTS:
    return failure("SKATTEKONTO_ACCOUNT_NOT_ALLOWED", details={"account": account, "allowed": list(SKATTEKONTO_LEDGER_ACCOUNTS)})
  as_of = today_iso_stockholm()
  before = await _read_state(ctx, as_of)
  if not before.ok:
    return before
  if account not in before.data["choices"]:
    details = {"account": account, "allowed": before.data["choices"], "entity_type": before.data["entity_type"]}
    return failure("SKATTEKONTO_ACCOUNT_NOT_ALLOWED", details=details)
  previous = before.data["account"]
  left = Decimal(0) if previous == account else _balance_on(before.data, previous)
  left_on_previous = json_number(left) if left else None

  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview={"account": account, "previous_account": previous, "left_on_previous": left_on_previous})

  chart_failure = await _ensure_chart_account(ctx, account)
  if chart_failure is not None:
    return chart_failure

  saved = await write_company_settings(ctx.session, ctx.user_id, ctx.company_id, {"skattekonto_account": account})
  if not saved.ok:
    return OperationOutcome(ok=False, code=saved.code, message_sv=saved.message_sv, details=saved.details, error=saved.error)
  ctx.log.info("skattekonto account chosen", companyId=str(ctx.company_id), account=account, previous=previous)

  after = await _read_state(ctx, as_of)
  if not after.ok:
    return after
  return OperationOutcome(ok=True, data={"state": _answered(after.data), "previous_account": previous, "left_on_previous": left_on_previous})


def skattekonto_transfer_business_event(entry_date: str, amount: Decimal, pending_operation_id: str | None) -> dict[str, Any]:
  """The transfer draft's business event, recorded while POSTING_EVENTS is on. A balance moved between two of the company's own accounts,
  booked as an ordinary verifikat, so it is ledger.manual filed under the skattekonto; no party, subject or direction, as no money moves."""
  return {
    "kind": "ledger.manual",
    "category": "se.tax.settlement",
    "occurredOn": entry_date,
    "currency": "SEK",
    "amount": amount,
    "amountSek": amount,
    "pendingOperationId": pending_operation_id,
    "mappingVersion": posting_port.mapping_version("taxAccountTransfer"),
    "jurisdiction": "SE",
  }


async def create_skattekonto_transfer_draft(ctx: LedgerOperationContext, *, entry_date: str | None = None) -> OperationOutcome:
  """Draft (never post) one verifikat that moves the balance left on the account the company no longer uses to the one it uses now, as of
  `entry_date` (today by default). Refused when nothing is left on the old account or no open period covers the date."""
  assert ctx.user_id is not None
  day = today_iso_stockholm() if entry_date is None else entry_date
  state = await _read_state(ctx, day)
  if not state.ok:
    return state
  to = state.data["account"]
  from_ = next((account for account in state.data["choices"] if account != to), None)
  amount = _balance_on(state.data, from_) if from_ else Decimal(0)
  if not from_ or not amount:
    return failure("SKATTEKONTO_TRANSFER_NOTHING_TO_MOVE", details={"from_account": from_, "to_account": to, "entry_date": day})
  fiscal_period_id = await engine.find_fiscal_period(ctx.session, ctx.company_id, day)
  if not fiscal_period_id:
    # Most often the new räkenskapsår is not created yet: the year is missing, not locked.
    return failure("NO_OPEN_PERIOD_FOR_DATE", details={"entry_date": day})
  value = round_ore(abs(amount))
  description = f"Omföring av skattekontot från {from_} till {to}"
  origin = f"Utkast skapat när skattekontots konto ändrades till {to}. Saldot på {from_} per {day}."
  # A debit balance on the old account (an överskott at Skatteverket) moves as a debit to the new one; a credit balance the other way.
  debit, credit = (to, from_) if amount > 0 else (from_, to)
  lines = [
    {"account_number": debit, "debit_amount": value, "credit_amount": Decimal(0), "line_description": description},
    {"account_number": credit, "debit_amount": Decimal(0), "credit_amount": value, "line_description": description},
  ]
  chart_failure = await _ensure_chart_account(ctx, to)
  if chart_failure is not None:
    return chart_failure
  entry = await posting_port.draft_journal_entry(
    ctx.session,
    ctx.company_id,
    ctx.user_id,
    event=lambda: skattekonto_transfer_business_event(day, value, commit_scope.committing_operation_id()),
    input_={
      "fiscal_period_id": fiscal_period_id,
      "entry_date": day,
      "description": description,
      "source_type": "manual",
      "notes": f"{origin} Kontrollera beloppet mot skattekontoutdraget innan du bokför.",
      "lines": lines,
    },
  )
  ctx.log.info("skattekonto transfer drafted", companyId=str(ctx.company_id), **{"from": from_}, to=to, journalEntryId=str(entry["id"]))
  data = {"journal_entry_id": str(entry["id"]), "entry_date": day, "from_account": from_, "to_account": to, "amount": json_number(value)}
  return OperationOutcome(ok=True, created=True, data=data)
