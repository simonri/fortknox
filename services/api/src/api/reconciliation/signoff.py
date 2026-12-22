"""Sign-off ("Markera som avstämd t.o.m. <datum>") and its undo (port of src/lib/reconciliation/signoff.ts, ported early
by reconciliation.api.01). A sign-off is refused unless the engine explains every difference through the date
(unexplained_difference 0; open rows listed on the bridge are allowed), or it is forced with a note; it records the
numbers as they stood."""

from decimal import Decimal
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import today_iso_stockholm
from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.logger import create_logger
from api.common.zod import js_trim
from api.events.bus import event_bus
from api.events.types import ReconciliationReopened, ReconciliationSignedOff, event
from api.money import round_ore
from api.reconciliation import accounts, db, signoff_store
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
  """signOffAccount: `{dry_run: True, would_sign}` or `{dry_run: False, signoff}`; None for an unknown key or account.
  `input_`: {through_date, note?, force?, external_balance?}. Refusals raise ReconciliationSignoffError."""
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
  status = await accounts.get_account_status(session, company_id, account_key, today=today, window_to=through_date, window_from=window_from)
  if not status:
    return None
  as_of_date = status["as_of"][:10]
  if status["kind"] == "skattekonto" and through_date > as_of_date:
    raise ReconciliationSignoffError(f"Skattekontot är hämtat t.o.m. {as_of_date}. Hämta igen innan du stämmer av ett senare datum.", "NOT_FETCHED_THROUGH")

  if input_.get("external_balance") is not None:
    if status["kind"] != "manual" or (status.get("manual") or {}).get("specification"):
      raise ReconciliationSignoffError(
        "Kontot har redan en sanning utanför bokföringen (bank, Skatteverket, reskontra eller beräkning). Ange inget saldo manuellt; "  # noqa: ISC002
        "signera med en notering om något avviker.",
        "EXTERNAL_BALANCE_NOT_ALLOWED",
      )
    external = round_ore(db.num(input_["external_balance"]))
    difference = None if status["ledger_balance"] is None else round_ore(status["ledger_balance"] - external)
    status["external_balance"] = external
    status["difference"] = difference
    status["unexplained_difference"] = difference
    status["is_reconciled"] = difference is not None and abs(difference) < Decimal("0.005")

  # The rule is the explained difference: open rows the bridge lists are the specification an attestation may carry.
  # Whether nothing is left open is the status's is_reconciled, which the preview reports unchanged (crm#1183).
  unexplained = status["unexplained_difference"]
  explained = unexplained is not None and abs(unexplained) < Decimal("0.005")
  if not explained and not force:
    if unexplained is None:
      raise ReconciliationSignoffError(
        "Saldot utanför bokföringen är okänt, så kontot kan inte stämmas av. Hämta det först, eller signera med en notering.", "OUTSIDE_UNKNOWN"
      )
    raise ReconciliationSignoffError(
      "Kontot har en oförklarad differens. Koppla eller bokför raderna först, eller signera med en notering.",
      "NOT_RECONCILED",
      {"unexplained_difference": unexplained},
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
  return {"dry_run": False, "signoff": signoff}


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
