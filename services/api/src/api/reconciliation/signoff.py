"""Sign-off ("Markera som avstämd t.o.m. <datum>") and its undo (port of src/lib/reconciliation/signoff.ts, ported early
by reconciliation.api.01). A sign-off is refused unless the engine explains every difference through the date
(unexplained_difference 0; open rows listed on the bridge are allowed), or it is forced with a note; it records the
numbers as they stood.

On a bank account the bridge compares movements in the window, never balances. Beside it the sign-off carries the bank's
own balance against the books at the end of the date (bank_balance) and a warning when they differ or the bank has no
balance for the date. The warning never blocks. A bank account no bank connection feeds may instead be signed against the
statement's balance (external_balance), judged as on a manual account."""

from decimal import Decimal
from typing import Any, Literal, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import today_iso_stockholm
from api.common.format import format_currency
from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.logger import create_logger
from api.common.zod import js_trim
from api.events.bus import event_bus
from api.events.types import ReconciliationReopened, ReconciliationSignedOff, event
from api.money import round_ore
from api.reconciliation import accounts, bank_balance_check, db, signoff_store
from api.reconciliation.bank_balance_check import CountedTotal
from api.reconciliation.schemas import parse_account_key

log = create_logger("reconciliation/signoff")

type SignoffErrorCode = Literal[
  "INVALID_DATE",
  "DATE_IN_FUTURE",
  "NOT_FETCHED_THROUGH",
  "OUTSIDE_UNKNOWN",
  "NOT_RECONCILED",
  "NOTE_REQUIRED",
  "ALREADY_SIGNED_OFF",
  "SIGNOFF_NOT_FOUND",
  "ALREADY_REOPENED",
  "SIGNOFF_RACE",
  "EXTERNAL_BALANCE_NOT_ALLOWED",
]


type SignoffWarningCode = Literal["BANK_BALANCE_DIFFERS", "NO_BANK_BALANCE"]

_ZERO = Decimal("0.005")


class SignoffWarning(TypedDict):
  """What the signer should see beside a sign-off; never a refusal."""

  code: SignoffWarningCode
  # Plain Swedish, for the signer.
  message: str


class SignoffBeforeHistory(TypedDict):
  history_start: str
  difference: Decimal


class SignoffBankBalance(TypedDict):
  """Bank accounts: the bank's own balance against the booked balance on the account at the end of the through-date, as
  bank_balance_check.py reads them. Shown and warned about, never judged."""

  as_of: str
  # What the bank reported for the day, else the balance after its last row through it; None when the feed has none.
  bank_balance: Decimal | None
  # Booked balance at the end of as_of, opening balance included; None when it cannot be read in the account's currency.
  booked_balance: Decimal | None
  # bank_balance - booked_balance; None when either is unknown.
  difference: Decimal | None
  unbooked: CountedTotal | None
  # The part of the difference from before the bank's first row: usually an opening balance that never reached the books.
  before_history: SignoffBeforeHistory | None
  rest: Decimal | None


class ReconciliationSignoffError(Exception):
  def __init__(self, message: str, code: SignoffErrorCode, details: dict[str, Any] | None = None) -> None:
    super().__init__(message)
    self.message = message
    self.code = code
    self.details = details


def _v8_date_only_valid(value: str) -> bool:
  """`Date.parse` on an ISO_DATE_RE-shaped string: month 01-12 and day 01-31 whatever the month (DECISIONS,
  reconciliation.api.01 assertScope)."""
  month = int(value[5:7])
  day = int(value[8:10])
  return 1 <= month <= 12 and 1 <= day <= 31


async def _fiscal_period_start_for(session: AsyncSession, company_id: Any, through_date: str) -> str | None:
  async def run() -> list[dict[str, Any]]:
    return await db.rows(
      session,
      """
      SELECT period_start FROM fiscal_periods
       WHERE company_id = CAST(:c AS uuid) AND period_start <= CAST(:d AS text)::date AND period_end >= CAST(:d AS text)::date
       ORDER BY period_start DESC LIMIT 1
      """,
      {"c": str(company_id), "d": through_date},
    )

  try:
    async with session.begin_nested():
      found = await run()
  except Exception as err:
    log.warn("fiscal period lookup failed for sign-off window", {"companyId": str(company_id), "throughDate": through_date, "error": str(err)})
    return None
  start = found[0].get("period_start") if found else None
  return start if isinstance(start, str) and is_iso_date_shaped(start) else None


async def _has_bank_connection(session: AsyncSession, company_id: Any, cash_account_id: str) -> bool:
  """Whether a bank connection feeds the cash account. A failed read throws rather than let a stated balance through, and
  a row that is gone counts as connected: only an account known to have no connection takes a stated balance."""
  row = await db.one(
    session,
    "SELECT bank_connection_id FROM cash_accounts WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)",
    {"c": str(company_id), "id": cash_account_id},
  )
  return row is None or bool(row["bank_connection_id"])


async def _bank_balance_at(session: AsyncSession, company_id: Any, status: dict[str, Any], through_date: str) -> SignoffBankBalance | None:
  """The bank's balance against the books at the end of the through-date, from the status read with balance_check_on.
  Without a balance from the bank the booked side still comes along, so the signer can hold it against the statement.
  None for an account kept in another currency than the ledger, or a date outside every fiscal year: the books hold no
  balance to compare the bank's with there, so nothing is claimed either way."""
  if status["kind"] != "bank":
    return None
  bank = status.get("bank") or {}
  check = bank.get("balance_check")
  if check:
    before = check["before_history"]
    return {
      "as_of": check["as_of"],
      "bank_balance": check["bank_balance"],
      "booked_balance": check["booked_balance"],
      "difference": check["difference"],
      "unbooked": check["unbooked"],
      "before_history": {"history_start": before["history_start"], "difference": before["difference"]} if before else None,
      "rest": check["rest"],
    }
  refusal = bank.get("balance_check_refusal")
  if refusal in ("FOREIGN_CURRENCY_ACCOUNT", "NO_FISCAL_PERIOD"):
    return None
  booked: Decimal | None = None
  if refusal == "NO_BANK_BALANCE":
    try:
      async with session.begin_nested():
        booked = await bank_balance_check.booked_balance_on_day(session, company_id, status["account_number"], through_date)
    except Exception as err:
      log.warn("booked balance for sign-off failed", {"companyId": str(company_id), "accountKey": status["account_key"], "error": str(err)})
  return {
    "as_of": through_date,
    "bank_balance": None,
    "booked_balance": booked,
    "difference": None,
    "unbooked": None,
    "before_history": None,
    "rest": None,
  }


def _bank_balance_warning(comparison: SignoffBankBalance | None, account_number: str, currency: str) -> SignoffWarning | None:
  if not comparison:
    return None
  day = comparison["as_of"]
  bank, booked, difference = comparison["bank_balance"], comparison["booked_balance"], comparison["difference"]
  unbooked, before = comparison["unbooked"], comparison["before_history"]

  def money(amount: Decimal) -> str:
    return format_currency(amount, currency)

  if bank is not None and booked is not None and difference is not None:
    if abs(difference) < _ZERO:
      return None
    # The parts the user can act on, as the account page names them.
    unbooked_part = ""
    if unbooked and unbooked["count"] > 0:
      rows = "1 banktransaktion" if unbooked["count"] == 1 else f"{unbooked['count']} banktransaktioner"
      unbooked_part = f" {rows} utan verifikation står för {money(unbooked['total'])}."
    before_part = ""
    if before and abs(before["difference"]) >= _ZERO:
      before_part = (
        f" Av skillnaden ligger {money(before['difference'])} före bankens första transaktion {before['history_start']}, "  # noqa: ISC002
        "oftast ett ingående saldo som aldrig bokfördes."
      )
    return {
      "code": "BANK_BALANCE_DIFFERS",
      "message": (
        f"Bankens saldo per {day} är {money(bank)}, men {account_number} visar {money(booked)} samma dag: en skillnad på {money(difference)}."  # noqa: ISC002
        f"{unbooked_part}{before_part} Signeringen stoppas inte av det; kontrollera skillnaden mot kontoutdraget."
      ),
    }
  same_day = f" (bokfört samma dag: {money(booked)})" if booked is not None else ""
  return {
    "code": "NO_BANK_BALANCE",
    "message": (
      f"Det finns inget saldo från banken per {day} att jämföra {account_number} med{same_day}. "  # noqa: ISC002
      "Signeringen stoppas inte av det; kontrollera saldot mot kontoutdraget."
    ),
  }


async def sign_off_account(
  session: AsyncSession,
  company_id: Any,
  user_id: Any,
  account_key: str,
  input_: dict[str, Any],
  *,
  dry_run: bool = False,
  today: str | None = None,
) -> dict[str, Any] | None:
  """signOffAccount: `{dry_run: True, would_sign}` or `{dry_run: False, signoff, bank_balance, warning}`; None for an
  unknown key or account. `input_`: {through_date, note?, force?, external_balance?}. Refusals raise
  ReconciliationSignoffError; a NOT_RECONCILED one on a bank account carries the balance comparison too.

  `external_balance` is the balance per the signer's underlag, in ledger sign (liabilities negative): only for manual
  accounts without a system specification and bank accounts no bank connection feeds."""
  parsed = parse_account_key(account_key)
  if not parsed:
    return None
  today = today or today_iso_stockholm()
  through_date = input_["through_date"]
  if not is_iso_date_shaped(through_date) or not _v8_date_only_valid(through_date):
    raise ReconciliationSignoffError("Ogiltigt datum. Ange ÅÅÅÅ-MM-DD.", "INVALID_DATE")
  if through_date > today:
    raise ReconciliationSignoffError("Du kan inte stämma av framåt i tiden.", "DATE_IN_FUTURE")
  raw_note = input_.get("note")
  note = js_trim(raw_note) if isinstance(raw_note, str) and js_trim(raw_note) else None
  force = input_.get("force") is True
  if force and not note:
    raise ReconciliationSignoffError("Skriv en rad om varför du signerar trots att allt inte är förklarat.", "NOTE_REQUIRED")

  window_from = await _fiscal_period_start_for(session, company_id, through_date) if parsed.kind == "bank" else None
  status = await accounts.get_account_status(
    session,
    company_id,
    account_key,
    today=today,
    window_to=through_date,
    window_from=window_from,
    balance_check_on=through_date if parsed.kind == "bank" else None,
  )
  if not status:
    return None
  as_of_date = status["as_of"][:10]
  if status["kind"] == "skattekonto" and through_date > as_of_date:
    raise ReconciliationSignoffError(f"Skattekontot är hämtat t.o.m. {as_of_date}. Hämta igen innan du stämmer av ett senare datum.", "NOT_FETCHED_THROUGH")

  # A stated balance would only hide a real difference where the system keeps a specification or a feed. A bank account no
  # bank connection feeds has no balance from the bank to hold the books against: there the statement's balance is taken
  # as on a manual account (Accounted's decision 2026-11-23).
  stated = None if input_.get("external_balance") is None else round_ore(db.num(input_["external_balance"]))
  stated_on_bank = (
    stated is not None and parsed.kind == "bank" and status["kind"] == "bank" and not await _has_bank_connection(session, company_id, parsed.cash_account_id)
  )
  if stated is not None and not stated_on_bank and (status["kind"] != "manual" or (status.get("manual") or {}).get("specification")):
    raise ReconciliationSignoffError(
      "Kontot har redan en sanning utanför bokföringen (bank, Skatteverket, reskontra eller beräkning). Ange inget saldo manuellt; "  # noqa: ISC002
      "signera med en notering om något avviker.",
      "EXTERNAL_BALANCE_NOT_ALLOWED",
    )
  if stated_on_bank and (status.get("bank") or {}).get("balance_check_refusal") == "FOREIGN_CURRENCY_ACCOUNT":
    raise ReconciliationSignoffError(
      "Kontot förs i en annan valuta än bokföringen, så ett angivet saldo kan inte jämföras med det bokförda. "  # noqa: ISC002
      "Signera utan saldo, med en notering om något avviker.",
      "EXTERNAL_BALANCE_NOT_ALLOWED",
    )

  bank_balance = await _bank_balance_at(session, company_id, status, through_date)
  warning = _bank_balance_warning(bank_balance, status["account_number"], status["currency"])

  if stated is not None:
    # A bank account's own ledger_balance is what the books moved in the window, so there the booked side at the end of
    # the date is the bank balance comparison's.
    ledger = (bank_balance["booked_balance"] if bank_balance else None) if stated_on_bank else status["ledger_balance"]
    difference = None if ledger is None else round_ore(ledger - stated)
    status["external_balance"] = stated
    status["ledger_balance"] = ledger
    status["difference"] = difference
    status["unexplained_difference"] = difference
    status["is_reconciled"] = difference is not None and abs(difference) < _ZERO
    # The statement's balance is the one the bank had none of.
    if warning and warning["code"] == "NO_BANK_BALANCE":
      warning = None

  # The rule is the explained difference: open rows the bridge lists are the specification an attestation may carry.
  # Whether nothing is left open is the status's is_reconciled, which the preview reports unchanged (crm#1183).
  unexplained = status["unexplained_difference"]
  explained = unexplained is not None and abs(unexplained) < _ZERO
  if not explained and not force:
    if unexplained is None:
      raise ReconciliationSignoffError(
        "Saldot utanför bokföringen är okänt, så kontot kan inte stämmas av. Hämta det först, eller signera med en notering.", "OUTSIDE_UNKNOWN"
      )
    raise ReconciliationSignoffError(
      "Kontot har en oförklarad differens. Koppla eller bokför raderna först, eller signera med en notering.",
      "NOT_RECONCILED",
      {"unexplained_difference": unexplained, **({"bank_balance": bank_balance, "warning": warning} if bank_balance else {})},
    )

  latest = await signoff_store.get_latest_signoff(session, company_id, account_key)
  if latest and latest["through_date"] >= through_date:
    raise ReconciliationSignoffError(
      f"Kontot är redan avstämt t.o.m. {latest['through_date']}. Öppna den signeringen igen om du vill ändra.", "ALREADY_SIGNED_OFF"
    )

  preview = {
    "account_key": account_key,
    "through_date": through_date,
    "external_balance": status["external_balance"],
    "ledger_balance": status["ledger_balance"],
    "unexplained_difference": unexplained,
    "is_reconciled": status["is_reconciled"],
    "forced": not explained,
    "previous_through_date": latest["through_date"] if latest else None,
    "bank_balance": bank_balance,
    "warning": warning,
  }
  if dry_run:
    return {"dry_run": True, "would_sign": preview}

  try:
    signoff = await signoff_store.insert_signoff(
      session,
      company_id,
      {
        "account_key": account_key,
        "through_date": through_date,
        "external_balance": status["external_balance"],
        "ledger_balance": status["ledger_balance"],
        "unexplained_difference": unexplained,
        "note": note,
        "signed_by": user_id,
      },
    )
  except Exception as err:
    message = str(err).lower()
    if "ux_account_reconciliations_active" in message or "duplicate key" in message:
      raise ReconciliationSignoffError("Kontot signerades precis av någon annan. Ladda om.", "SIGNOFF_RACE") from err
    raise

  try:
    await event_bus.emit(
      event(
        ReconciliationSignedOff(
          account_key=account_key,
          signoff_id=signoff["id"],
          through_date=through_date,
          unexplained_difference=unexplained,
          user_id=str(user_id),
          company_id=str(company_id),
        )
      ),
      session=session,
    )
  except Exception as err:
    log.warn("reconciliation.signed_off emit failed", {"companyId": str(company_id), "accountKey": account_key, "error": str(err)})
  return {"dry_run": False, "signoff": signoff, "bank_balance": bank_balance, "warning": warning}


async def reopen_signoff(
  session: AsyncSession, company_id: Any, user_id: Any, account_key: str, signoff_id: str, *, reason: str | None = None
) -> dict[str, Any] | None:
  """reopenSignoff: stamp a sign-off reopened (the row stays as history); None for an unknown key."""
  parsed = parse_account_key(account_key)
  if not parsed:
    return None
  existing = await signoff_store.get_signoff_by_id(session, company_id, account_key, signoff_id)
  if not existing:
    raise ReconciliationSignoffError("Signeringen hittades inte.", "SIGNOFF_NOT_FOUND")
  if existing.get("reopened_at"):
    raise ReconciliationSignoffError("Signeringen är redan öppnad igen.", "ALREADY_REOPENED")
  trimmed = js_trim(reason) if isinstance(reason, str) and js_trim(reason) else None
  updated = await signoff_store.stamp_reopen(session, company_id, signoff_id, reopened_by=user_id, reason=trimmed)
  if not updated:
    raise ReconciliationSignoffError("Signeringen öppnades precis av någon annan.", "SIGNOFF_RACE")
  try:
    await event_bus.emit(
      event(
        ReconciliationReopened(
          account_key=account_key, signoff_id=signoff_id, through_date=updated["through_date"], reason=trimmed, user_id=str(user_id), company_id=str(company_id)
        )
      ),
      session=session,
    )
  except Exception as err:
    log.warn("reconciliation.reopened emit failed", {"companyId": str(company_id), "accountKey": account_key, "error": str(err)})
  return updated
