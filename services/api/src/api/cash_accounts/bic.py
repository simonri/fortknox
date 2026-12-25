"""How the payment files read a BIC: its bank part."""

from api.common.js_regex import js_re

_WS = js_re(r"\s")


def bic_bank_part(bic: str | None) -> str:
  """`(bic ?? '').replace(/\\s/g, '').toUpperCase().slice(0, 8)`: 'swedsess' and ' SWEDSESSXXX' name the same bank."""
  return _WS.sub("", bic or "").upper()[:8]
