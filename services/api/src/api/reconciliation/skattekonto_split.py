"""ONE Skatteverket event over SEVERAL open verifikat on the skattekonto account (port of
src/lib/reconciliation/skattekonto-split.ts, crm#1183): the skattekonto mirror of the bank's 1:N split. Typical shape: an
imported verifikat that booked the event at the wrong amount and a second one that corrected it (+37 and -8 for +29).

What you can link is what the open ledger list shows, at the amount it shows: every verifikat in the engine's open list,
in no live settlement, the open amounts summing to the event to the öre. Nothing is booked and no verifikat changes.

A skattekonto row has ONE pointer (journal_entry_id). It goes to the primary verifikat (the event's sign, largest open
amount), and the primary's remainder and the other verifikat, which then sum to zero, are recorded as a settlement in
account_reconciliation_settlements. Undo is the row's unlink (unmatch_link), which also stamps the settlement.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.db_error import db_error
from api.common.format import format_currency
from api.common.invariants.uuid import is_uuid
from api.common.logger import create_logger
from api.money import round_ore
from api.reconciliation import db
from api.reconciliation import ledger_settlement_store as store
from api.reconciliation import skattekonto_reconciliation as skattekonto
from api.skatteverket import service as skatteverket

log = create_logger("reconciliation/skattekonto-split")

type SkattekontoSplitRefusal = Literal[
  "UNSUPPORTED_PAIR_SHAPE",
  "NOT_FOUND",
  "ROW_IGNORED",
  "ALREADY_LINKED",
  "ENTRY_NOT_FOUND",
  "ENTRY_REVERSED",
  "ENTRY_NOT_OPEN",
  "ALREADY_SETTLED",
  "PAIR_NOT_CLOSED",
  "LINK_RACE",
]

MAX_SKATTEKONTO_SPLIT = 50
"""Most verifikat one event is spread over (the settlement's own bound)."""


def _refuse(code: SkattekontoSplitRefusal, message: str) -> dict[str, Any]:
  return {"ok": False, "code": code, "message": message}


def _kr(amount: Any) -> str:
  return format_currency(amount, "SEK", minimum_fraction_digits=2)


async def split_skattekonto_row(
  session: AsyncSession,
  company_id: Any,
  user_id: Any,
  row_id: str,
  journal_entry_ids: Sequence[str],
  *,
  dry_run: bool = False,
  allocations: Sequence[Mapping[str, Any]] | None = None,
  account: str | None = None,
) -> dict[str, Any]:
  """splitSkattekontoRow: `{ok: True, slices, primary_journal_entry_id, settlement_id}` (slices are {journal_entry_id,
  amount}, settlement_id None on a dry run) or `{ok: False, code, message}`. `allocations`: the slices a staged preview
  showed, refused unless each still equals the open amount. Raises on a failed read or write."""
  ids = list(dict.fromkeys(journal_entry_ids))
  if len(ids) != len(journal_entry_ids):
    return _refuse("UNSUPPORTED_PAIR_SHAPE", "Samma verifikat förekommer flera gånger i paret.")
  if not 2 <= len(ids) <= MAX_SKATTEKONTO_SPLIT:
    return _refuse("UNSUPPORTED_PAIR_SHAPE", f"En händelse kan kopplas mot 2 till {MAX_SKATTEKONTO_SPLIT} verifikat.")
  for i in (row_id, *ids):
    if not is_uuid(i):
      return _refuse("NOT_FOUND", f"{i} är inget giltigt id. Kontrollera id:t.")

  row, error = await db.attempt(
    session,
    lambda: db.one(
      session,
      """
      SELECT id, belopp_skatteverket, journal_entry_id, is_ignored, status FROM skattekonto_transactions
       WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
      """,
      {"id": row_id, "c": str(company_id)},
    ),
  )
  if error:
    raise db_error(error, "Kunde inte läsa skattekonto-transaktionen") from error
  if not row:
    return _refuse("NOT_FOUND", f"Skattekonto-transaktionen {row_id} finns inte i företaget. Kontrollera id:t.")
  if row["is_ignored"]:
    return _refuse("ROW_IGNORED", "Händelsen är ignorerad. Återställ den innan du kopplar.")
  if row["journal_entry_id"]:
    return _refuse("ALREADY_LINKED", "Händelsen är redan kopplad till ett verifikat.")
  if row["status"] != "booked":
    return _refuse("PAIR_NOT_CLOSED", "En kommande händelse kan inte kopplas ännu.")
  account = account or await skatteverket.resolve_skattekonto_account(session, company_id)
  event = round_ore(db.num(row["belopp_skatteverket"]))
  if event == 0:
    return _refuse("PAIR_NOT_CLOSED", f"En händelse på 0 kr flyttar inget på {account} och kopplas inte mot verifikat.")

  entry_rows, error = await db.attempt(
    session,
    lambda: db.rows(
      session,
      """
      SELECT id, status, entry_date, voucher_series, voucher_number FROM journal_entries
       WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))
      """,
      {"c": str(company_id), "ids": ids},
    ),
  )
  if error:
    raise db_error(error, "Kunde inte läsa verifikaten") from error
  entries = {e["id"]: e for e in entry_rows or []}
  for i in ids:
    entry = entries.get(i)
    if not entry:
      return _refuse("ENTRY_NOT_FOUND", f"Verifikationen {i} finns inte i företaget. Kontrollera id:t.")
    if entry["status"] == "reversed":
      return _refuse("ENTRY_REVERSED", f"Verifikat {format_voucher(entry)} ({i}) är makulerat och kan inte kopplas.")
    if entry["status"] != "posted":
      return _refuse("ENTRY_NOT_FOUND", f"Verifikationen {i} är inte bokförd.")

  live = await store.fetch_live_ledger_settlements(session, company_id, account)
  taken = next((m for m in live if m.journal_entry_id in entries), None)
  if taken:
    return _refuse(
      "ALREADY_SETTLED",
      f"Verifikat {format_voucher(entries[taken.journal_entry_id])} ingår redan i en annan koppling på {account}. "
      + f"Koppla bort den först ({taken.settlement_id}).",
    )

  # The engine's own open list, so "open" has one definition.
  status = await skattekonto.get_skattekonto_reconciliation_status(session, company_id, account=account)
  if not status:
    return _refuse("NOT_FOUND", "Skattekontot är inte hämtat för företaget.")
  if status.ledger_read_failed:
    raise RuntimeError(f"Kunde inte läsa bokföringen på {account}. Försök igen.")

  slices: list[dict[str, Any]] = []
  for i in ids:
    open_ = status.open_ledger.get(i)
    if not open_:
      return _refuse(
        "ENTRY_NOT_OPEN",
        f"Verifikat {format_voucher(entries[i])} står inte bland verifikaten på {account} utan händelse hos Skatteverket: det är redan förklarat av "
        + f"kopplade händelser, saknar rad på {account}, är en ingående balans eller en makulering, eller ligger före den hämtade historiken.",
      )
    slices.append({"journal_entry_id": i, "amount": open_["amount"]})
  total = sum((round_ore(s["amount"]) for s in slices), Decimal(0))
  if total != event:
    return _refuse(
      "PAIR_NOT_CLOSED",
      f"Verifikaten har tillsammans {_kr(total)} öppet på {account} och händelsen är {_kr(event)}. "
      + "En händelse kopplas mot flera verifikat bara när de tillsammans är exakt händelsens belopp.",
    )
  if allocations is not None:
    given = {a["journal_entry_id"]: a["amount"] for a in allocations}
    if len(given) != len(allocations) or set(given) != set(ids):
      return _refuse("UNSUPPORTED_PAIR_SHAPE", "allocations måste ange ett belopp för varje verifikat i paret, och inga andra.")
    changed = next((s for s in slices if round_ore(db.num(given[s["journal_entry_id"]])) != round_ore(s["amount"])), None)
    if changed:
      return _refuse(
        "PAIR_NOT_CLOSED",
        f"Verifikat {format_voucher(entries[changed['journal_entry_id']])} har {_kr(changed['amount'])} öppet på {account}, "
        + f"inte {_kr(given[changed['journal_entry_id']])}. På skattekontot kopplas varje verifikat med hela sitt öppna belopp.",
      )

  # The pointer goes to the verifikat that carries the event's sign the most; date, then id, decide a tie so a dry run
  # and its commit agree.
  same_sign = [s for s in slices if s["amount"] != 0 and (s["amount"] > 0) == (event > 0)]
  if not same_sign:
    return _refuse("PAIR_NOT_CLOSED", f"Inget av verifikaten har händelsens tecken på {account}.")
  primary = min(same_sign, key=lambda s: (-abs(s["amount"]), entries[s["journal_entry_id"]]["entry_date"], s["journal_entry_id"]))
  primary_id = primary["journal_entry_id"]
  if dry_run:
    return {"ok": True, "slices": slices, "primary_journal_entry_id": primary_id, "settlement_id": None}

  # The primary's remainder once the row is on it (left out when the row explains it all), and the others whole: they sum
  # to zero because the slices sum to the event.
  remainder = round_ore(primary["amount"] - event)
  members = [*([{"journal_entry_id": primary_id, "amount": remainder}] if remainder != 0 else []), *(s for s in slices if s is not primary)]

  # The row's guarded pointer first: a concurrent link of the row raises LINK_RACE before anything else is written.
  await skatteverket.link_skattekonto_row(session, company_id, row_id, primary_id, allow_remainder=True, account=account)
  settlement_id = str(uuid4())
  written = await store.insert_ledger_settlement(session, company_id, settlement_id=settlement_id, account_number=account, settled_by=user_id, entries=members)
  if not written.ok:
    # Never leave the row on the primary with the rest unexplained.
    try:
      async with session.begin_nested():
        await skatteverket.unlink_skattekonto_row(session, company_id, row_id)
    except Exception as err:
      log.error(  # noqa: TRY400 (the TS logs the message, no traceback)
        "split rollback failed: the row stays linked to its primary verifikat",
        err,
        {"companyId": str(company_id), "rowId": row_id, "journalEntryId": primary_id},
      )
    if written.duplicate:
      return _refuse("LINK_RACE", "Ett av verifikaten kopplades precis av någon annan. Ladda om och försök igen.")
    raise RuntimeError(f"Kunde inte koppla händelsen mot verifikaten: {written.message}")
  log.info("skattekonto row split over verifikat", {"companyId": str(company_id), "rowId": row_id, "settlementId": settlement_id, "entries": len(ids)})
  return {"ok": True, "slices": slices, "primary_journal_entry_id": primary_id, "settlement_id": settlement_id}


async def release_skattekonto_settlement_of(
  session: AsyncSession, company_id: Any, user_id: Any, journal_entry_id: str | None, account: str | None = None
) -> str | None:
  """releaseSkattekontoSettlementOf: after a row is unlinked from the verifikat, the live settlement it is in can no longer
  sum to zero, so it is stamped undone. Its id, or None when the verifikat was in none."""
  account = account or await skatteverket.resolve_skattekonto_account(session, company_id)
  live = await store.fetch_live_ledger_settlements(session, company_id, account)
  member = next((m for m in live if m.journal_entry_id == journal_entry_id), None)
  if not member:
    return None
  await store.stamp_ledger_settlement_undone(session, company_id, account, member.settlement_id, user_id)
  return member.settlement_id


async def undo_skattekonto_settlement(
  session: AsyncSession, company_id: Any, user_id: Any, settlement_id: str, account: str | None = None
) -> dict[str, Any] | None:
  """undoSkattekontoSettlement: undo a settlement by its id; its verifikat return to the open list. The row a 1:N link put
  on the primary stays linked to it with its remainder. `{settlement_id, journal_entry_ids}`; None when the id is no live
  settlement on the skattekonto account."""
  if not is_uuid(settlement_id):
    return None
  account = account or await skatteverket.resolve_skattekonto_account(session, company_id)
  journal_entry_ids = await store.stamp_ledger_settlement_undone(session, company_id, account, settlement_id, user_id)
  if not journal_entry_ids:
    return None
  log.info("skattekonto settlement undone", {"companyId": str(company_id), "settlementId": settlement_id, "entries": len(journal_entry_ids)})
  return {"settlement_id": settlement_id, "journal_entry_ids": journal_entry_ids}
