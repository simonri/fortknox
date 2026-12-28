"""The accounts of the momsdeklaration, read off VAT_ACCOUNT_TABLE (src/lib/reports/vat-declaration.ts)."""

from api.vat.moms_box_mapping import VAT_ACCOUNT_TABLE

# The declared rows of the table by ruta field. Reverse-charge purchase bases are read from the cost account the entry posted
# to, not from the supplier's classification.
ACCOUNT_RUTA: dict[str, dict[str, str]] = {
  account: {"box": f"ruta{row['box']}", "side": row["side"]} for account, row in VAT_ACCOUNT_TABLE.items() if row.get("declared") is not False
}

VAT_ACCOUNTS: list[str] = list(ACCOUNT_RUTA)
VAT_OUTPUT_ACCOUNTS: list[str] = [account for account, mapping in ACCOUNT_RUTA.items() if account.startswith("26") and mapping["side"] == "credit"]
VAT_INPUT_ACCOUNTS: list[str] = [account for account, mapping in ACCOUNT_RUTA.items() if mapping["box"] == "ruta48"]
# Redovisningskonto för moms and momsfordran: what a momsredovisning nets to.
VAT_SETTLEMENT_NET_ACCOUNTS: list[str] = ["2650", "1650"]
