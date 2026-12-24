"""The beloppsspärr of ABL 17 kap. 3 § as one comparison (src/lib/bokslut/arsredovisning/dividend-equity.ts)."""

from api.money import Number, js_math_round, to_double


def _ore(amount: Number) -> float:
  return js_math_round(to_double(amount) * 100)


def dividend_exceeds_free_equity(dividend: Number, free_equity: Number) -> bool:
  """A dividend may not exceed the fritt eget kapital it is taken from. The årsredovisning's completeness check
  (AR-DIVIDEND-EXCEEDS-EQUITY, the board's proposal against the balance sheet) and the dividend register in Bolaget (the stämma's
  decision against the last adopted balance sheet adjusted for later transfers) answer through this one function, compared in
  whole öre so float drift never decides it."""
  dividend_ore = _ore(dividend)
  return dividend_ore > 0 and dividend_ore > _ore(free_equity)
