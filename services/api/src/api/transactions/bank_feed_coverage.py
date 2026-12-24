"""Which banks Open Payments reaches, by the Enable Banking bank name (port of src/lib/bank-feed/bank-coverage.ts, ported
early by banking.delta.07). The web keeps its own copy (apps/web/src/lib/bank-feed/bank-coverage.ts).
"""

from collections.abc import Callable, Mapping
from typing import Any, Literal

from api.common.zod import js_trim

UNCOVERED_BANK_NEEDLES: tuple[str, ...] = ("wise", "paypal", "norwegian", "first card", "juni", "wamo", "pleo")
"""Banks Open Payments does not reach at all, as substrings of the lower-cased Enable Banking bank name. Checked BEFORE
the name match against the Open Payments list: "Nordea First Card" would otherwise match "Nordea". The SQL counter
(bank_switch_progress) takes this same list as its argument."""


def bank_covered_by_open_payments(bank_name: str | None) -> bool:
  """Whether Open Payments reaches this bank (every bank not on the uncovered list counts as covered)."""
  name = js_trim(bank_name or "").lower()
  if not name:
    return True
  return not any(needle in name for needle in UNCOVERED_BANK_NEEDLES)


def enable_banking_way_on(bank_name: str | None, campaign_applies_to_company: bool) -> Literal["switch", "import"]:
  """Where an Enable Banking connection goes on once the old provider no longer carries it: the switch where the
  campaign applies to the company and Open Payments reaches the bank, the bank file import otherwise."""
  return "switch" if campaign_applies_to_company and bank_covered_by_open_payments(bank_name) else "import"


def bank_reached(bank_name: str | None, reached: bool | None = None) -> bool:
  """Whether the Koppla banken flow may go on with a bank: the server's answer for this company, else the list."""
  return reached if isinstance(reached, bool) else bank_covered_by_open_payments(bank_name)


def enable_banking_offers(open_payments_available: bool) -> Callable[[Mapping[str, Any]], bool] | None:
  """The banks "Anslut ny bank" offers a new connection to once Open Payments is open to the company: only those it
  does not reach (crm#1363). None offers every bank."""
  return (lambda bank: not bank_covered_by_open_payments(bank["name"])) if open_payments_available else None
