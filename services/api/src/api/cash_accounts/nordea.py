"""Nordea's own ids on a pain.001 payment file (lib/payments/nordea.ts, banking.api.14).

Typed stub: only what lib/api/schemas.ts reads at the f55bc8614 pin, ported early by platform.delta.03
(stubs/platform.csv).
"""

# JS regex sources, matched with api.common.zod.compile_js_regex.
NORDEA_SIGNER_ID_PATTERN = r"^[A-Z0-9]{1,35}$"
NORDEA_AGREEMENT_ID_PATTERN = r"^[A-Z0-9]{1,35}$"

# Why a Nordea debtor's pain.001 cannot be made, in Swedish.
NORDEA_SIGNER_ID_MISSING_SV = (
  "Nordea kräver företagets Signer ID och avtals-ID i betalfilen. Du får båda av Nordea, och Nordea visar Signer ID när en fil "
  + "avvisas för fel Signer ID. Fyll i dem under Inställningar → Fakturor."
)
NORDEA_AGREEMENT_ID_MISSING_SV = (
  "Nordea kräver företagets avtals-ID (CCM-avtalet) i betalfilen. Du får det av Nordea; i Nordea Business börjar det med NB, "
  + "till exempel NB123456. Fyll i det under Inställningar → Fakturor."
)
