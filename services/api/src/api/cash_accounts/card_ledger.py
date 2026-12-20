"""Company cards (företagskort): which liability account a card books on (lib/cash-accounts/card-ledger.ts,
banking.api.13).

Typed stub: only what lib/api/schemas.ts reads at the f55bc8614 pin, ported early by platform.delta.03
(stubs/platform.csv), and isCardLedgerAccount, which lib/bookkeeping/bank-leg.ts and counterparty-templates.ts call,
copied verbatim by bookkeeping.delta.19 (stubs/bookkeeping.csv). The ledger allowlist mirrors the
cash_accounts_card_shape CHECK.
"""

from typing import Any

from api.common.zod import compile_js_regex

# JS regex sources, matched with api.common.zod.compile_js_regex.
CARD_LEDGER_PATTERN = r"^(248\d|289[0469])$"
CASH_OR_CARD_LEDGER_PATTERN = r"^(19\d{2}|248\d|289[0469])$"
CARD_LEDGER_RANGE_TEXT = "2480-2489, 2890, 2894, 2896 eller 2899"


_CARD_LEDGER = compile_js_regex(CARD_LEDGER_PATTERN)


def is_card_ledger_account(account: Any) -> bool:
  """isCardLedgerAccount: a ledger a company card may book on (a string, never a number)."""
  return bool(account) and isinstance(account, str) and _CARD_LEDGER.search(account) is not None
