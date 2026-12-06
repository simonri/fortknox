"""Nordea's own ids on a pain.001 payment file (lib/payments/nordea.ts, banking.api.14).

Typed stub: only what lib/api/schemas.ts reads at the f55bc8614 pin, ported early by platform.delta.03
(stubs/platform.csv).
"""

# JS regex sources, matched with api.common.zod.compile_js_regex.
NORDEA_SIGNER_ID_PATTERN = r"^[A-Z0-9]{1,35}$"
NORDEA_AGREEMENT_ID_PATTERN = r"^[A-Z0-9]{1,35}$"
