"""Change which 19xx ledger account a connected bank account books on, on any bank connection (crm#1395, crm#1387, PH 211;
port of src/lib/cash-accounts/ledger-change.ts).

The bank pickers set the ledger account when a bank is connected, and the Enable Banking picker could change it later. An
Open Payments connection had no way back: its account step locks an account the company already books ("Samma som förut"),
and its settings row offered only Förnya and Koppla bort. A customer who mapped the plusgiro account onto 1931 instead of
1920 had to ask support, and so did the next six.

This is the one provider-neutral door for that change. It reads the connection's configuration, keeps every account
switched on or off as it is, gives the asked accounts their new ledger accounts and saves the whole selection through
save_bank_account_selection, the single writer of a bank account's ledger account for every aggregator. The rules are the
picker's:
  - a posted verifikat is never rewritten: what is booked stays on the old ledger account (the count is in the preview, so
    the UI can say so);
  - the cash account row is the bank account, so its unbooked transactions follow it to the new ledger account (they
    resolve their ledger account from the row when they are booked);
  - a ledger account held by another synced account of the same connection is traded: that account takes the mover's old
    one (a swap, in the preview as its own line);
  - an account that is not synced keeps its ledger account as a soft claim and yields it when a synced account asks for it,
    as in the picker;
  - a ledger account held elsewhere (another connection, another physical account) is refused by the database with a
    sentence naming that account;
  - a move that carries the account's invoice payee details to the row already on the new ledger account is owner/admin
    only, as every payee write is: a member is refused up front, on the preview too (crm#1683);
  - rows that end up on one account twice, once per channel (statement files on the new ledger account, the feed of the
    moved account), are folded to one per movement, as the import would have: planned before the save while the accounts are
    apart, set aside after it (api.cash_accounts.move_twins).
A dry run answers the moves with their counts and writes nothing.

Accounted's reads were requests of their own; here each caught read or write runs in a savepoint, so an answered failure
leaves the request's transaction usable.
"""

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from api.agent import service as operations
from api.bookkeeping.bank_leg import is_cash_ledger
from api.bookkeeping.cash_account_busy import is_cash_account_busy, retry_while_cash_account_busy
from api.cash_accounts import configuration, manage
from api.cash_accounts.invoice_payee import is_bank_cash_account
from api.cash_accounts.ledger_slots import currency_key, physical_account_key
from api.cash_accounts.ledger_suggestions import cash_account_booked_rows
from api.cash_accounts.manage import CashAccountOperationContext
from api.cash_accounts.selection_refusal import bank_account_label, iban_last4
from api.common.composition.ledger_move_twins import LEDGER_MOVE_TWINS
from api.common.js_error import database_error_fields
from api.common.structured_errors import has_error_entry
from api.common.user_facing import user_facing_code
from api.common.zod import js_trim
from api.events.bus import event_bus
from api.events.types import BankConnectionAccountSelectionChanged, event
from api.invoices.service import OperationOutcome

_MAX_ACCOUNTS = 50

_NOT_ACTIVE = OperationOutcome(ok=False, code="BANK_LEDGER_CHANGE_NOT_ACTIVE")
_LEDGER_CONFLICT = OperationOutcome(ok=False, code="BANK_SELECTION_LEDGER_CONFLICT")


def _invalid(reason: str, **extra: Any) -> OperationOutcome:
  return OperationOutcome(ok=False, code="VALIDATION_ERROR", details={"field": "accounts", "reason": reason, **extra})


def _save_failure(error: Exception) -> OperationOutcome:
  """A refusal the selection save raised: the sentence naming the bank account when it carries one
  (api.cash_accounts.configuration), else the registered name, else a server error. An open stub of another module is no
  refusal and stays an error."""
  if isinstance(error, NotImplementedError):
    raise error
  named = user_facing_code(error)
  if named:
    return OperationOutcome(ok=False, code=named, error=error)
  fields = database_error_fields(error) if isinstance(error, DBAPIError) else None
  message = fields["message"] if fields else str(error)
  if has_error_entry(message):
    return OperationOutcome(ok=False, code=message)
  code = fields["code"] if fields else getattr(error, "code", None)
  if code == "P0002":
    return OperationOutcome(ok=False, code="NOT_FOUND")
  if isinstance(code, str) and has_error_entry(code):
    return OperationOutcome(ok=False, code=code)
  return OperationOutcome(ok=False, code="INTERNAL_ERROR", error=error)


def _stored_accounts(raw: Any) -> list[dict[str, Any]]:
  if not isinstance(raw, list):
    return []
  return [entry for entry in raw if isinstance(entry, dict) and isinstance(entry.get("uid"), str)]


def _upper_currency(value: Any) -> str:
  return ("SEK" if value is None else str(value)).upper()


async def _cash_rows(ctx: CashAccountOperationContext) -> list[dict[str, Any]]:
  rows = await ctx.session.execute(
    text(
      """SELECT id::text AS id, ledger_account, bank_connection_id::text AS bank_connection_id, external_uid, iban, currency
                FROM cash_accounts WHERE company_id = :c"""
    ),
    {"c": ctx.company_id},
  )
  return [dict(row) for row in rows.mappings()]


async def _row_counts(ctx: CashAccountOperationContext, cash_account_id: str | None) -> tuple[int, int]:
  """The company's bank rows: how many of a cash account's rows are booked and unbooked."""
  if not cash_account_id:
    return 0, 0
  booked = await cash_account_booked_rows(ctx.session, ctx.company_id, cash_account_id)
  unbooked = await ctx.session.execute(
    text("SELECT count(*) FROM open_bank_rows WHERE company_id = :c AND cash_account_id = :ca"), {"c": ctx.company_id, "ca": cash_account_id}
  )
  return booked, unbooked.scalar_one()


async def change_bank_account_ledgers(
  ctx: CashAccountOperationContext, connection_id: str, accounts: Sequence[Mapping[str, Any]], *, dry_run: bool = False
) -> OperationOutcome:
  """changeBankAccountLedgers: `accounts` is `[{uid, ledger_account}]`; the answer (or the preview) `{connection_id, moves:
  [{uid, name, iban_last4, currency, cash_account_id, from_ledger, to_ledger, booked_rows, unbooked_rows, swapped}]}`.
  `from_ledger` is None when the account has no ledger account yet, `booked_rows` are the bank rows already booked on it
  (their verifikat stay there), `unbooked_rows` those that book on `to_ledger` from now on, and `swapped` marks an account
  that moves because another account asked for its ledger account."""
  if not accounts:
    return _invalid("none_given")
  if len(accounts) > _MAX_ACCOUNTS:
    return _invalid("too_many")
  if any(not is_cash_ledger(r["ledger_account"]) for r in accounts):
    return OperationOutcome(ok=False, code="VALIDATION_ERROR", details={"field": "ledger_account", "reason": "not_a_bank_account"})
  if len({r["uid"] for r in accounts}) != len(accounts):
    return _invalid("duplicate_account")
  asked = {r["ledger_account"]: r["uid"] for r in accounts}
  if len(asked) != len(accounts):
    return _LEDGER_CONFLICT

  try:
    async with ctx.session.begin_nested():
      snapshot = await configuration.read_bank_configuration(ctx.session, ctx.company_id, connection_id)
  except Exception as error:
    return _save_failure(error)
  connection = snapshot["connection"]
  # A connection waiting for its first account choice is configured in its picker, and an ended one has nothing to change
  # until it is renewed.
  if connection["status"] != "active":
    return _NOT_ACTIVE

  stored = _stored_accounts(connection["accounts_data"])
  by_uid = {a["uid"]: a for a in stored}
  for request in accounts:
    account = by_uid.get(request["uid"])
    if account is None:
      return _invalid("unknown_account", uid=request["uid"])
    # Switching an account on is the account choice, made in the picker.
    if account.get("enabled") is False:
      return _invalid("not_synced", uid=request["uid"])

  try:
    async with ctx.session.begin_nested():
      cash_rows = await _cash_rows(ctx)
  except DBAPIError as error:
    return _save_failure(error)

  own_rows = {r["external_uid"]: r for r in reversed(cash_rows) if r["bank_connection_id"] == connection["id"]}

  def current_ledger(account: Mapping[str, Any]) -> str | None:
    row = own_rows.get(account["uid"])
    return row["ledger_account"] if row is not None else account.get("ledger_account")

  # Where every synced account ends up: the asked ones on their new ledger accounts, a sibling sitting on one of those on
  # the mover's old one.
  final_ledger: dict[str, str] = {r["uid"]: r["ledger_account"] for r in accounts}
  swapped: set[str] = set()
  for account in stored:
    if account.get("enabled") is False or account["uid"] in final_ledger:
      continue
    ledger = current_ledger(account)
    if not ledger:
      continue
    mover = asked.get(ledger)
    if not mover:
      final_ledger[account["uid"]] = ledger
      continue
    freed = current_ledger(by_uid[mover])
    if not freed or freed in asked:
      return _LEDGER_CONFLICT
    final_ledger[account["uid"]] = freed
    swapped.add(account["uid"])
  synced = set(final_ledger.values())
  if len(synced) != len(final_ledger):
    return _LEDGER_CONFLICT

  moves: list[dict[str, Any]] = []
  try:
    async with ctx.session.begin_nested():
      for account in stored:
        to_ledger = final_ledger.get(account["uid"])
        from_ledger = current_ledger(account)
        if to_ledger is None or to_ledger == from_ledger:
          continue
        row = own_rows.get(account["uid"])
        booked, unbooked = await _row_counts(ctx, row["id"] if row else None)
        currency = account.get("currency")
        moves.append(
          {
            "uid": account["uid"],
            "name": js_trim(account.get("name") or "") or None,
            "iban_last4": iban_last4(account.get("iban")),
            "currency": _upper_currency(row["currency"] if currency is None and row else currency),
            "cash_account_id": row["id"] if row else None,
            "from_ledger": from_ledger,
            "to_ledger": to_ledger,
            "booked_rows": booked,
            "unbooked_rows": unbooked,
            "swapped": account["uid"] in swapped,
          }
        )
      # A move onto a ledger account another row keeps carries the account's invoice payee details to that row (crm#1445),
      # and where customers are told to pay is owner/admin only (cash_accounts_payee_admin_only). A member is told so here,
      # on the preview too and before anything is written, instead of the database's generic refusal at the save (crm#1683).
      payee_move = await _move_carrying_payee(ctx, connection["id"], moves, cash_rows, by_uid)
  except Exception as error:
    return _save_failure(error)
  if payee_move is not None:
    denied = await operations.require_company_admin(ctx.session, ctx.user_id, ctx.company_id, _payee_admin_message(payee_move, connection["bank_name"]))
    if denied is not None:
      return replace(denied, code="BANK_LEDGER_CHANGE_PAYEE_ADMIN_ONLY")

  view = {"connection_id": connection["id"], "moves": moves}
  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview=view)
  if not moves:
    return OperationOutcome(ok=True, data=view)

  # The rows this move will put on one account that no import compared, planned while the accounts are still apart.
  twin_plans = await _plan_move_twins(ctx, connection["id"], moves, cash_rows)
  selections = [_selection(account, final_ledger.get(account["uid"]), synced, cash_rows) for account in stored]

  # CASH_ACCOUNT_OPERATION_BUSY means another write to the company's bank rows (a booking being numbered, a sync step) held
  # a lock the bank guards take without waiting: the same save a moment later goes through, so it is tried again as the
  # other bank-row writers do before the dialog says so (crm#1702). A refusal that is not busy is answered at once.
  async def save() -> dict[str, Any] | Exception:
    try:
      async with ctx.session.begin_nested():
        return await configuration.save_bank_account_selection(ctx.session, ctx.company_id, ctx.user_id, connection["id"], snapshot["token"], selections)
    except Exception as error:
      return error

  saved = await retry_while_cash_account_busy(save, lambda outcome: isinstance(outcome, Exception) and is_cash_account_busy(outcome))
  if isinstance(saved, Exception):
    return _save_failure(saved)
  try:
    await event_bus.emit(
      event(
        BankConnectionAccountSelectionChanged(
          connection_id=connection["id"],
          bank_name=connection["bank_name"],
          previous_status=connection["status"],
          new_status=saved["status"],
          enabled_count=len(final_ledger),
          total_count=len(stored),
          user_id=str(ctx.user_id),
          company_id=str(ctx.company_id),
          ledger_changes=[{"cashAccountId": m["cash_account_id"], "uid": m["uid"], "from": m["from_ledger"], "to": m["to_ledger"]} for m in moves],
        )
      ),
      session=ctx.session,
    )
  except Exception as error:
    ctx.log.error("bank ledger change event not emitted", connectionId=connection["id"], message=str(error))  # noqa: TRY400 - logged as the TS log.error did
  ctx.log.info("bank account ledger changed", connectionId=connection["id"], moves=len(moves))
  await _apply_move_twins(ctx, connection["id"], twin_plans)
  return OperationOutcome(ok=True, data=view)


def _selection(account: Mapping[str, Any], ledger: str | None, synced: set[str], cash_rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
  """The save's entry for one stored account."""
  currency = _upper_currency(account.get("currency"))
  if ledger:
    # The row of the same physical account already on that ledger account is kept (the picker's rule); a row of this
    # connection that moves is re-ledgered in place by the save.
    physical = physical_account_key({"iban": account.get("iban"), "currency": currency})
    reuse = next((r["id"] for r in cash_rows if physical_account_key(r) == physical and r["ledger_account"] == ledger), None) if physical else None
    return {"uid": account["uid"], "enabled": True, "currency": currency, "ledger_account": ledger, "reuse_cash_account_id": reuse}
  # Not synced: it keeps its ledger account until a synced account takes it.
  own = account.get("ledger_account")
  kept = {"ledger_account": own} if own and own not in synced else {}
  return {"uid": account["uid"], "enabled": False, "currency": currency, **kept, "reuse_cash_account_id": None}


async def _plan_move_twins(
  ctx: CashAccountOperationContext, connection_id: str, moves: Sequence[Mapping[str, Any]], cash_rows: Sequence[Mapping[str, Any]]
) -> list[Any]:
  """Per move: the moving account against the accounts already on the ledger account it moves to that the save can merge into
  it, i.e. not this connection's (those trade places) and with no bank identity (an account of statement files; one with the
  same IBAN was compared by every import, one with another IBAN is another bank account). Never fails the move: a plan that
  cannot be read is skipped and the rows stay as they are."""
  plans: list[Any] = []
  for move in moves:
    if not move["cash_account_id"]:
      continue
    targets = [
      r["id"]
      for r in cash_rows
      if r["ledger_account"] == move["to_ledger"]
      and r["id"] != move["cash_account_id"]
      and r["bank_connection_id"] != connection_id
      and physical_account_key(r) is None
    ]
    if not targets:
      continue
    try:
      async with ctx.session.begin_nested():
        plans.append(await LEDGER_MOVE_TWINS.prepare(ctx.session, ctx.company_id, move["cash_account_id"], targets))
    except Exception as error:
      ctx.log.warning("channel twins not planned for a ledger move", connectionId=connection_id, cashAccountId=move["cash_account_id"], message=str(error))
  return plans


async def _apply_move_twins(ctx: CashAccountOperationContext, connection_id: str, plans: Sequence[Any]) -> None:
  """After the save: the planned copies now on one account are set aside. Never fails the move, which is done."""
  for plan in plans:
    planned = len(plan["set_aside"])
    if not planned and not plan["over_booked_buckets"]:
      continue
    try:
      set_aside = 0
      if planned:
        async with ctx.session.begin_nested():
          set_aside = await LEDGER_MOVE_TWINS.apply(ctx.session, ctx.company_id, plan, {"actor_user_id": str(ctx.user_id), "correlation_id": connection_id})
      ctx.log.info(
        "channel twins after a ledger move",
        connectionId=connection_id,
        planned=planned,
        setAside=set_aside,
        overBookedBuckets=plan["over_booked_buckets"],
      )
    except Exception as error:
      ctx.log.error("channel twins not set aside after a ledger move", connectionId=connection_id, planned=planned, message=str(error))  # noqa: TRY400 - logged as the TS log.error did


_PAYEE_DEPENDENCIES = frozenset({"invoice-configuration", "invoice-default"})


async def _move_carrying_payee(
  ctx: CashAccountOperationContext,
  connection_id: str,
  moves: Sequence[Mapping[str, Any]],
  cash_rows: Sequence[Mapping[str, Any]],
  by_uid: Mapping[str, Mapping[str, Any]],
) -> Mapping[str, Any] | None:
  """The first move whose save would carry the account's invoice payee details and payee default onto the row already on its
  new ledger account, or None. The conditions of that carry in promote_psd2_cash_account other than the role: the account's
  own row has payee details or the default, the new ledger may be printed as payee (BAS 1920-1999) and the row kept has none
  of its own. The row kept is the same physical account already on that ledger, or a row with no bank connection and no IBAN
  (statement files or typed in, crm#1445). A row of this connection trades places instead, and a move the database refuses
  for everyone (another bank account on the ledger, invoices naming the row, underlag on a reconciliation, two sets of payee
  details) is left to that refusal."""

  async def dependencies(cash_account_id: str) -> set[str]:
    return set(await manage.cash_account_retirement_dependencies(ctx.session, ctx.company_id, cash_account_id) or ())

  for move in moves:
    if not move["cash_account_id"] or not is_bank_cash_account({"ledger_account": move["to_ledger"]}):
      continue
    account = by_uid[move["uid"]]
    currency = currency_key(account.get("currency"))
    physical = physical_account_key({"iban": account.get("iban"), "currency": currency})

    def keeps(r: Mapping[str, Any], move: Mapping[str, Any] = move, physical: str | None = physical, currency: str = currency) -> bool:
      if r["ledger_account"] != move["to_ledger"] or r["id"] == move["cash_account_id"] or r["bank_connection_id"] == connection_id:
        return False
      key = physical_account_key(r)
      if physical is not None and key == physical:
        return True
      return r["bank_connection_id"] is None and key is None and currency_key(r["currency"]) == currency

    keeper = next((r for r in cash_rows if keeps(r)), None)
    if keeper is None:
      continue
    own = await dependencies(move["cash_account_id"])
    if not own & _PAYEE_DEPENDENCIES or own - _PAYEE_DEPENDENCIES - {"reconciliation"}:
      continue
    if await dependencies(keeper["id"]) & _PAYEE_DEPENDENCIES:
      continue
    return move
  return None


def _payee_admin_message(move: Mapping[str, Any], bank_name: str | None) -> str:
  """The member's answer for that move: which account, from where to where, and who can make it."""
  label = bank_account_label({"name": move["name"], "bank_name": bank_name, "iban_last4": move["iban_last4"]})
  account = "bankkontot" if label == "ett annat bankkonto" else label
  return (
    f"Bytet av {account} från {move['from_ledger']} till {move['to_ledger']} flyttar också betalningsuppgifterna för fakturor, "
    + "och dem kan bara företagets ägare eller en administratör ändra. Inget sparades. Be en ägare eller administratör att göra bytet."
  )


_LEDGER_ADMIN_MESSAGE = "Bara företagets ägare eller en administratör kan byta bokföringskonto på ett bankkonto."


async def change_cash_account_ledgers(ctx: CashAccountOperationContext, accounts: Sequence[Mapping[str, Any]], *, dry_run: bool = False) -> OperationOutcome:
  """changeCashAccountLedgers: the same change, `[{cash_account_id, ledger_account}]`, named by the cash accounts an agent
  lists (gnubok_list_cash_accounts) instead of the connection's account uids: the door of operation
  cash-accounts.change-ledgers (crm#1663). Every named account must be synced by one bank connection; the rest is
  change_bank_account_ledgers. Owner/admin only, on a dry run too, so a stage is refused up front and the approval checks
  the approving user."""
  denied = await operations.require_company_admin(ctx.session, ctx.user_id, ctx.company_id, _LEDGER_ADMIN_MESSAGE)
  if denied is not None:
    return denied
  if not accounts:
    return _invalid("none_given")
  if len(accounts) > _MAX_ACCOUNTS:
    return _invalid("too_many")
  ids = list(dict.fromkeys(r["cash_account_id"] for r in accounts))
  if len(ids) != len(accounts):
    return _invalid("duplicate_account")

  try:
    async with ctx.session.begin_nested():
      found = await ctx.session.execute(
        text("""SELECT id::text AS id, bank_connection_id::text AS bank_connection_id, external_uid FROM cash_accounts
                 WHERE company_id = :c AND id = ANY(CAST(CAST(:ids AS text[]) AS uuid[]))"""),
        {"c": ctx.company_id, "ids": ids},
      )
      rows = {row["id"]: row for row in found.mappings()}
  except DBAPIError as error:
    return _save_failure(error)
  missing = next((i for i in ids if i not in rows), None)
  if missing is not None:
    return OperationOutcome(ok=False, code="CASH_ACCOUNT_NOT_FOUND", details={"cash_account_id": missing})
  # An account no bank connection syncs has no bank feed to follow it: its ledger account is not this door's to change.
  unsynced = next((i for i in ids if not rows[i]["bank_connection_id"] or not rows[i]["external_uid"]), None)
  if unsynced is not None:
    return _invalid("not_bank_connected", cash_account_id=unsynced)
  connections = {rows[i]["bank_connection_id"] for i in ids}
  if len(connections) > 1:
    return _invalid("several_connections")

  return await change_bank_account_ledgers(
    ctx,
    connections.pop(),
    [{"uid": rows[r["cash_account_id"]]["external_uid"], "ledger_account": r["ledger_account"]} for r in accounts],
    dry_run=dry_run,
  )
