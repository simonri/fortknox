"""Company cards (företagskort): which liability account a card books on (port of src/lib/cash-accounts/card-ledger.ts).

A card is a cash account of kind 'card'. Its statement rows book against the card's own ledger the way a bank row books
against its 19xx account: a purchase D cost / K card, the monthly payment D card / K bank. The ledger is the debt to the
issuer, so it lives on the liability side:

  2890, 2894, 2896, 2899   övriga kortfristiga skulder (BAS 2026)
  2480-2489                kontokredit, kortfristig

2893 (skulder till närstående) and the other 289x accounts carry their own BAS meanings and are never a card. The same
allowlist is the database CHECK cash_accounts_card_shape, so a cash account on any of these ledgers is a card and nothing
else.
"""

from collections.abc import Iterable, Mapping
from typing import Any

from api.common.js_regex import js_re

# JS regex sources, matched with api.common.zod.compile_js_regex by the schemas.
CARD_LEDGER_PATTERN = r"^(248\d|289[0469])$"
CASH_OR_CARD_LEDGER_PATTERN = r"^(19\d{2}|248\d|289[0469])$"
CARD_LEDGER_RANGE_TEXT = "2480-2489, 2890, 2894, 2896 eller 2899"

_CARD_LEDGER = js_re(CARD_LEDGER_PATTERN)

# Suggestion order: 2890 first (the account Fortnox gives its own card), then 2899 (Bokio's), the other two free 289x
# accounts and finally kontokredit.
CARD_LEDGER_ORDER: tuple[str, ...] = ("2890", "2899", "2894", "2896", *(f"248{n}" for n in range(10)))


def is_card_ledger_account(account: str | None) -> bool:
  """A ledger a company card may book on (a string, never a number)."""
  return bool(account) and _CARD_LEDGER.search(account) is not None


def is_card_cash_account(account: Mapping[str, Any] | None) -> bool:
  """Whether a cash account row is a company card. A row without kind is a bank row."""
  return account is not None and account.get("kind") == "card"


def card_ledgers_of(accounts: Iterable[Mapping[str, Any]]) -> list[str]:
  """The ledgers of the company's cards, in list order."""
  return [account["ledger_account"] for account in accounts if is_card_cash_account(account)]


def suggest_card_ledger(taken: Iterable[str], usage: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
  """The ledger a new card gets, `{"ledger", "skipped"}`: the first candidate in CARD_LEDGER_ORDER that no other cash
  account holds (`taken`) and no verifikat uses (`usage`: ledger -> {lines, balance?}; a ledger missing there is unused),
  so the card's ledger carries the card alone and its balance can be reconciled with the statement. `skipped` is the first
  free candidate ahead of the suggestion that already carries other verifikat (usually 2890 as a catch-all), so a dialog can
  say why the card got another account. When every free candidate is in use, the first free one is suggested and reported
  as skipped too; `ledger` is None when every candidate is taken."""
  held = set(taken)
  free = [ledger for ledger in CARD_LEDGER_ORDER if ledger not in held]
  if not free:
    return {"ledger": None, "skipped": None}

  def used(ledger: str) -> bool:
    return (usage.get(ledger) or {}).get("lines", 0) > 0

  def skipped_of(ledger: str) -> dict[str, Any]:
    return {"ledger": ledger, "lines": 0, **(usage.get(ledger) or {})}

  unused = next((ledger for ledger in free if not used(ledger)), None)
  if unused is None:
    return {"ledger": free[0], "skipped": skipped_of(free[0])}
  # Everything free ahead of the first unused ledger is used.
  return {"ledger": unused, "skipped": skipped_of(free[0]) if free[0] != unused else None}
