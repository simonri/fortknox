"""Transaction titles and external ids (port of src/lib/transactions/external-id.ts, in part: FALLBACK_DESCRIPTION,
ported early by banking.api.04 for the Enable Banking convert_transaction). The rest of the file lands with
banking.api.08."""

FALLBACK_DESCRIPTION = "Okänd transaktion"
"""Swedish-first placeholder for transactions a bank/import source gives no usable title. Centralized so every import
path and the tests agree."""
