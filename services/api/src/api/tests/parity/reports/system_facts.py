"""The facts record_reports_api02.py generates, as the port's systemdokumentation takes them, and Accounted's texts as Fortknox words
them."""

import re
from typing import Any

from api.reports.systemdokumentation import build_systemdokumentation

_RULES = {
  "cashPartialPayments": "cash_partial_payments",
  "customerLoss": "customer_loss",
  "counterpartySetoff": "counterparty_setoff",
  "collections": "collection_settlement",
  "collectionSettlement": "collection_settlement",
}

# The texts that name what Fortknox runs on instead (docs/port/DECISIONS.md), and the product.
_OURS = {
  "databasfunktionen commit_journal_entry": "programmets bokföringsfunktion (commit_entry)",
  "Supabase Storage (krypterad)": "Objektlagring (S3-kompatibel)",
  "leverantören; databas och filer lagras i Sverige (AWS, Stockholm).": "leverantören.",
  "isolerad i databasen (Row Level Security)": "varje databasfråga avgränsas till det",
  "Accounteds egna": "Accounteds egna",
  "Accounted": "Fortknox",
}


def systemdokumentation_report(facts: dict[str, Any]) -> dict[str, Any]:
  return build_systemdokumentation(
    {
      **facts,
      "cash_accounts": facts["cashAccounts"],
      "api_keys": facts["apiKeys"],
      "dimensions": [d["name"] for d in facts["dimensions"]],
      "connections": {key for key, on in facts["connections"].items() if on},
      "switched_rules": {side: {_RULES[key] for key, on in flags.items() if on} for side, flags in facts["switchedRules"].items()},
      "env": {re.sub("([A-Z])", r"_\1", key).lower(): value for key, value in facts["env"].items()},
    }
  )


def our_texts(value: Any) -> Any:
  if isinstance(value, str):
    return re.sub("|".join(map(re.escape, _OURS)), lambda m: _OURS[m[0]], value)
  if isinstance(value, dict):
    return {key: our_texts(item) for key, item in value.items()}
  return [our_texts(item) for item in value] if isinstance(value, list) else value
