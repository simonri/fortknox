"""Request bounds of the reconciliation doors (lib/reconciliation/limits.ts, reconciliation.api.05).

Typed stub: only what lib/api/schemas.ts and the links body (api.reconciliation.schemas) read at the f55bc8614 pin,
ported early by platform.delta.03 and reconciliation.delta.01 (stubs/platform.csv).
"""

MAX_ROWS_PER_REQUEST = 1000
# One bank row split over at most this many vouchers or invoices: Math.floor((MAX_ROWS_PER_REQUEST - 1) / 2).
MAX_BANK_ROW_SPLIT = (MAX_ROWS_PER_REQUEST - 1) // 2
# Most verifikat ids one links request may name across all its pairs.
MAX_LINK_REQUEST_ENTRIES = 10_000
