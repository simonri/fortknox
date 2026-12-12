"""The BAS accounts that hold the accumulated av- och nedskrivningar of the immateriella and materiella
anläggningstillgångar (port of src/lib/bookkeeping/bas-data/accumulated-contra-accounts.ts, ledger.api.09): 10x8/10x9
to 12x8/12x9 (1019, 1118, 1229, 1249, ...). 1080-1089, 1180-1189 and 1280-1289 are förskott and pågående
nyanläggningar, not contras. Read on the first four characters, so a company's own sub-account counts as its BAS head.
"""

from api.common.zod import compile_js_regex

_ACCUMULATED_CONTRA = compile_js_regex(r"^1[012][0-79][89]$")


def is_accumulated_contra_account(account: str) -> bool:
  return _ACCUMULATED_CONTRA.search(account[:4]) is not None
