"""src/lib/invoices/register-booked-rules.ts: the rules for registering an invoice its verifikat already booked. Only the
rate rule is here so far (ported early by invoicing.delta.09 for the registration linker); invoicing.api.26 brings the
rest."""

from api.money import js_math_round

MAX_EXCHANGE_RATE = 100000
"""invoices_exchange_rate_check and supplier_invoices_exchange_rate_check."""


def rate_giving_back(total: float, total_sek: float, stated: float | None = None) -> float | None:
  """rateGivingBack: the rate a foreign-currency invoice takes from the verifikat that booked it (crm#1039), one that
  gives the booked kronor back, so the reskontra agrees with 151x/244x and a payment clears them exactly. The first of
  `stated` (the rate the verifikat's own line names), total_sek / total at four decimals and at six whose product lies
  within 0.004 kr of total_sek; else the quotient itself. None when no rate the column accepts exists."""
  if total == 0:
    return None
  quotient = total_sek / total
  if not 0 < quotient < MAX_EXCHANGE_RATE:
    return None
  for rate in (stated, *(js_math_round(quotient * 10**places) / 10**places for places in (4, 6))):
    if rate is not None and 0 < rate < MAX_EXCHANGE_RATE and abs(total * rate - total_sek) <= 0.004:
      return rate
  return quotient
