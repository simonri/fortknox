"""What one capability grant says about how the company is covered (port of src/lib/entitlements/grant-coverage.ts).

The rule the billing page's coverage (get_company_entitlements) and the usage payer both read, so the page that says
"covered" and the stop that says "start a subscription" can never disagree:

  trial         the seeded trial: covers nothing
  seat          a multi_user grant: a seat, never the paid product
  subscription  a Stripe grant: the company's own subscription
  team          a team-scoped grant: a byrå's agreement (api.companies.team_agreement)
  agreement     any other company-scoped grant given by hand (manual, comp, connector): an agreement without a
                Stripe customer behind it

Pure: the callers read the rows.
"""

from collections.abc import Iterable
from datetime import datetime
from typing import Any, Literal

from api.companies.entitlement_keys import CAPABILITY

type GrantCoverage = Literal["trial", "seat", "subscription", "team", "agreement"]


def _field(row: Any, name: str) -> Any:
  return row.get(name) if isinstance(row, dict) else getattr(row, name, None)


def grant_coverage(row: Any) -> GrantCoverage:
  """`row` carries capability_key, source and (optionally) team_id, as a mapping or as attributes."""
  if _field(row, "source") == "trial":
    return "trial"
  if _field(row, "capability_key") == CAPABILITY.multi_user:
    return "seat"
  if _field(row, "source") == "stripe":
    return "subscription"
  if _field(row, "team_id"):
    return "team"
  return "agreement"


def is_live_grant(row: Any, now: datetime) -> bool:
  """Whether the grant still holds at `now`: open-ended, or ending later."""
  expires_at = _field(row, "expires_at")
  return expires_at is None or expires_at > now


def covered_by_agreement(rows: Iterable[Any], now: datetime) -> bool:
  """Whether any of the rows covers the company by an agreement given by hand, at `now`."""
  return any(is_live_grant(row, now) and grant_coverage(row) == "agreement" for row in rows)
