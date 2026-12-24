"""SRU code computation for a BAS account number (port of src/lib/bookkeeping/bas-data/sru-mapping.ts, ported early
by ledger.api.01).

The code is the INK2R (räkenskapsschema) field the account lands in when an aktiebolag files its income tax return,
taken from the same BAS-to-SRU mapping the INK2 engine files with (api.tax.ink2.account_mappings). One source of truth: the chart of accounts, the SIE #SRU records and the INK2R form can never disagree about
where an account belongs. Enskild firma files the NE-bilaga instead, which maps by account range at filing time and
never reads sru_code.
"""

import re

from api.accounts.bas_data.result_accounts import is_arets_resultat_account
from api.common.invariants.account_number import ACCOUNT_NUMBER_RE
from api.tax.ink2.account_mappings import INK2R_ACCOUNT_MAPPINGS, is_account_in_mapping

# 899x (resultat, årets resultat) is not range-mapped by the engine because the form splits it into vinst (7450) /
# förlust (7550) by sign at filing time. The official table lists 899x under 7450/7550; the chart shows 7450.
ARETS_RESULTAT_SRU = "7450"

# String.prototype.trim's WhiteSpace and LineTerminator set.
_JS_TRIM = "\t\n\v\f\r                  　﻿"
_ACCOUNT_NUMBER = re.compile(ACCOUNT_NUMBER_RE)


def compute_sru_code(account_number: str) -> str | None:
  """The INK2R SRU code for a BAS account number; None for numbers no INK2R post covers (e.g. malformed input)."""
  num = str(account_number).strip(_JS_TRIM)
  if not _ACCOUNT_NUMBER.search(num):
    return None
  if is_arets_resultat_account(num):
    return ARETS_RESULTAT_SRU
  for mapping in INK2R_ACCOUNT_MAPPINGS:
    if is_account_in_mapping(num, mapping):
      return mapping.sru_code
  return None
