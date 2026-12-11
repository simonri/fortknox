"""Company cards (företagskort): which liability account a card books on (lib/cash-accounts/card-ledger.ts,
banking.api.13).

Typed stub: only what lib/api/schemas.ts reads at the f55bc8614 pin, ported early by platform.delta.03
(stubs/platform.csv). The ledger allowlist mirrors the cash_accounts_card_shape CHECK.
"""

# JS regex sources, matched with api.common.zod.compile_js_regex.
CARD_LEDGER_PATTERN = r"^(248\d|289[0469])$"
CASH_OR_CARD_LEDGER_PATTERN = r"^(19\d{2}|248\d|289[0469])$"
CARD_LEDGER_RANGE_TEXT = "2480-2489, 2890, 2894, 2896 eller 2899"
