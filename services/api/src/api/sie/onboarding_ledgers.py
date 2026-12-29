"""The 19xx account onboarding proposes for each bank account the user ticks (ledgerClaims and allocateLedgers of
src/lib/onboarding-books/ledger.ts), on the server's own slot rule (api.cash_accounts.ledger_slots). The browser runs its
own copy, apps/web/src/lib/onboarding-books/ledger.ts; this one lets the server's allocation be held against it. Pure."""

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from api.cash_accounts.ledger_slots import CURRENCY_LEDGER_DEFAULTS, SlotHolder, holder_adoptable_by, overflow_ledger_slots


def ledger_claims(cash_accounts: Iterable[Mapping[str, Any]], connection_id: str | None) -> dict[str, Any]:
  """What `allocate_ledgers` needs of the company's cash_accounts rows, seen from one bank connection: `used` is every
  ledger held outside it, `connected` those another enabled connection syncs onto, `holders` those rows with the identity
  the server checks before it promotes one. A disabled row, or one left on a revoked connection, has no claim."""
  holders = [
    SlotHolder(
      ledger_account=row["ledger_account"],
      iban=row.get("iban"),
      currency=row.get("currency") or "",
      live=row["bank_connection_id"] is not None and row.get("enabled") is not False and (row.get("bank_connection") or {}).get("status") != "revoked",
    )
    for row in cash_accounts
    if row["bank_connection_id"] != connection_id
  ]
  return {
    "used": [holder["ledger_account"] for holder in holders],
    "connected": [holder["ledger_account"] for holder in holders if holder["live"]],
    "holders": holders,
  }


def allocate_ledgers(
  ticked: Sequence[Mapping[str, Any]],
  used: Iterable[str],
  picks: Mapping[str, str | None] | None = None,
  connected: Iterable[str] | None = None,
  chart: Iterable[str] = (),
  holders: Sequence[SlotHolder] = (),
) -> dict[str, str]:
  """uid -> ledger for every ticked `{uid, currency, iban?}`. Picks are placed first, so an account without one never
  overflows onto a slot a later account holds. A pick wins when its slot is free; otherwise the currency default, then the
  next overflow slot. `connected` block the currency default (every used ledger does when it is None), and so does a row
  in `holders` the account may not take over. Overflow reaches the numbers in `chart` last."""
  taken = set(used)
  blocks_default = set(taken) if connected is None else set(connected)
  chart_numbers = list(chart)
  out: dict[str, str] = {}

  def assign(uid: str, ledger: str) -> None:
    taken.add(ledger)
    blocks_default.add(ledger)
    out[uid] = ledger

  def default_open(account: Mapping[str, Any], default: str) -> bool:
    return default not in blocks_default and all(holder["ledger_account"] != default or holder_adoptable_by(dict(holder), dict(account)) for holder in holders)

  for account in ticked:
    pick = (picks or {}).get(account["uid"])
    if pick and (pick not in taken or (pick == CURRENCY_LEDGER_DEFAULTS.get(account["currency"].upper()) and default_open(account, pick))):
      assign(account["uid"], pick)
  for account in ticked:
    if account["uid"] in out:
      continue
    default = CURRENCY_LEDGER_DEFAULTS.get(account["currency"].upper())
    if default is None or not default_open(account, default):
      default = next(iter(overflow_ledger_slots(taken, chart_numbers)), "1940")
    assign(account["uid"], default)
  return out
