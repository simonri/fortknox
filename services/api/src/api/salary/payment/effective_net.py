"""The net amount actually paid out to an employee for a salary run (port of src/lib/salary/payment/effective-net.ts,
ported early by salary.api.01): the figure written into the pain.001 / Bankgirot LB files.

Bank details are only required when this is > 0: a zero payout (a nollkörning, or a net fully consumed by a
nettolöneavdrag) produces no payment-file line. Gating the bank-details requirement on this keeps the approve guard
and the payment-file generators in agreement.
"""

from collections.abc import Mapping
from typing import Any

from api.money import to_double


def effective_net_payout_double(sre: Mapping[str, Any]) -> float:
  """`net_salary + (tax_withheld - (tax_withheld_override ?? tax_withheld))` in the TS's doubles: net_salary was
  computed with the calculated tax, so an overridden tax shifts the payout by the difference."""
  net = to_double(sre["net_salary"])
  tax = to_double(sre["tax_withheld"])
  override = sre.get("tax_withheld_override")
  return net + (tax - (tax if override is None else to_double(override)))
