"""Card sub-accounts that only MIRROR the main account (port of src/lib/bank-sync/mirror-card-account.ts, ported
early by banking.api.01; core, since the ledger suggestions read it).

Svea Bank lists a debit-card settlement account next to the företagskonto (`BOKIO_Debit_Business`,
`SVEA_MQ_Debit_B2B`): no IBAN, no BBAN, the main account's balance, and an opposite-sign twin of every card purchase
(issue #2565). Such an account is never an account of its own: the callback stores it off and unmirrored and the
pickers never offer it. The name alone is not enough; the identifier check is what makes the match safe.
"""

from collections.abc import Mapping
from typing import Any

MIRROR_CARD_ACCOUNT_NAMES = frozenset({"BOKIO_Debit_Business", "SVEA_MQ_Debit_B2B"})
_JS_TRIM = "\t\n\v\f\r                  　﻿"


def _trimmed(value: Any) -> str:
  return value.strip(_JS_TRIM) if isinstance(value, str) else ""


def is_mirror_card_account(account: Mapping[str, Any]) -> bool:
  """True when the account is named as a known mirror card account AND carries neither IBAN nor BBAN (exact name
  after trimming)."""
  name = _trimmed(account.get("name"))
  if not name or name not in MIRROR_CARD_ACCOUNT_NAMES:
    return False
  if _trimmed(account.get("iban")):
    return False
  return not _trimmed(account.get("bban"))


def is_synced_account(account: Mapping[str, Any]) -> bool:
  """isSyncedAccount: whether a bank sync fetches this stored account: switched on (a missing flag counts as on, for rows
  that predate the per-account toggle) and never a mirror card account, whatever its flag says (crm#1097). Every sync
  path filters with this."""
  return account.get("enabled") is not False and not is_mirror_card_account(account)
