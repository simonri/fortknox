"""The signatory rule (firmateckning) as it is written in the board's decision and typed into verksamt.se (port of
src/lib/formation/documents/signatory.ts). The board can always sign for the company; the founders can add that the members sign one by one
or two together (Bolagsverket "Firmateckning", checked 2026-11-19)."""

from typing import Final

from api.corporate.formation.answers import SignatoryRule

SIGNATORY_RULE_TEXT: Final[dict[SignatoryRule, str]] = {
  "board": "Bolagets firma tecknas av styrelsen.",
  "board_or_each": "Bolagets firma tecknas av styrelsen. Firman tecknas även av styrelseledamöterna var för sig.",
  "board_or_two": "Bolagets firma tecknas av styrelsen. Firman tecknas även av två styrelseledamöter i förening.",
}
