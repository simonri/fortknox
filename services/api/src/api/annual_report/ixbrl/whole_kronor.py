"""Whole kronor and thousands of kronor, a half away from zero: how the årsredovisning rounds every figure it prints
and tags (src/lib/bokslut/ixbrl/whole-kronor.ts, thousand-kronor.ts), so a figure reads the same wherever it appears
and whatever its sign."""

from decimal import ROUND_HALF_UP, Decimal

from api.money import Number, round_ore

_KRONA = Decimal(1)


def round_whole(amount: Number) -> Decimal:
  return round_ore(amount).quantize(_KRONA, rounding=ROUND_HALF_UP) + 0


def round_thousands(amount: Number) -> Decimal:
  """Thousands of kronor (tkr), for a figure stated in tkr (the flerårsöversikt of a year that asks for it), in the
  iXBRL document and in the PDF, so the two state one figure.

  What is rounded is the whole-krona figure the statements print: 1 499 kr is 1 tkr, 1 500 kr is 2 tkr and -1 500 kr is
  -2 tkr. A tkr figure then never lies more than 500 kr from the kronor figure of the same post, which is what lets the
  iXBRL document tag the post at both scales (TA §2.7.3)."""
  return (round_whole(amount) / 1000).quantize(_KRONA, rounding=ROUND_HALF_UP) + 0
