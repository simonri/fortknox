"""How a point-of-sale day becomes a daily takings voucher (port of src/lib/pos-sales/settings.ts, ported early by
webshops.api.06): one account per way of paying, per VAT rate, for tips and for rounding. Stored per connection in
pos_connections.settings and always read merged over the defaults, so a stored map never needs every key.

Defaults follow BAS 2026 and the swedish-cash-register skill (references/cash-bookkeeping.md, verified against bas.se):

- card and Swish to 1686 Fordringar för kontokort och kuponger, the clearing account the acquirer's and the bank's payouts clear:
  the payout books against 1686, never as sales, so revenue is never booked twice;
- cash to 1910 Kassa;
- a redeemed gift card to 2421 Ej inlösta presentkort (a multi-purpose voucher carries no VAT when sold, so the redemption takes
  it);
- tips to 2820 Kortfristiga skulder till anställda: the liability route, which the skill makes the default until the company says
  the employer decides the split (then they are lön);
- sales per rate to 3001/3002/3003 with 2611/2621/2631;
- sales WITHOUT VAT have no default: in a restaurant they are as likely a gift card sold (2421, a liability) as an exempt sale
  (3004), and only a person knows which;
- invoice, prepaid and unrecognised tenders have no default either: the money arrives somewhere this voucher cannot see.

A kind or rate without an account stops the day at needs_review with the reason, never at a guessed account.
"""

import copy
from collections.abc import Mapping
from decimal import Decimal
from typing import Annotated, Any, Literal, TypedDict

from pydantic import ConfigDict

from api.common.api_schemas._shared import AccountNumber
from api.common.zod import OMIT, ZMoney, ZodModel, enum_record, gte, lte, safe_parse, zod_output
from api.mcp.connect_pos_contract import POS_TENDER_KINDS, PosTenderKind
from api.money import ORE_ROUNDING_ACCOUNT, ORE_ROUNDING_SETTLEMENT_MAX

_REVENUE_RATES = ("25", "12", "6", "0")
_VAT_RATES = ("25", "12", "6")
_MAPS = ("tender_accounts", "revenue_accounts", "vat_accounts")


class PosSalesSettings(TypedDict):
  tender_accounts: dict[str, str | None]
  revenue_accounts: dict[str, str | None]
  vat_accounts: dict[str, str | None]
  tips_account: str
  rounding_account: str
  max_rounding: Decimal
  """The largest difference per day booked as rounding; anything larger stops the day."""


type MaxRounding = Annotated[ZMoney, gte(0), lte(10)]

DEFAULT_POS_SALES_SETTINGS: PosSalesSettings = {
  "tender_accounts": {"card": "1686", "swish": "1686", "cash": "1910", "gift_card": "2421", "invoice": None, "prepaid": None, "other": None},
  "revenue_accounts": {"25": "3001", "12": "3002", "6": "3003", "0": None},
  "vat_accounts": {"25": "2611", "12": "2621", "6": "2631"},
  "tips_account": "2820",
  "rounding_account": ORE_ROUNDING_ACCOUNT,
  "max_rounding": ORE_ROUNDING_SETTLEMENT_MAX,
}


class PosSalesSettingsPatchSchema(ZodModel):
  """What a caller may send to change settings: any subset, nested maps merged key by key. Strict on every level: an unknown
  tender kind or rate is a typo, never silently dropped."""

  model_config = ConfigDict(extra="forbid")

  tender_accounts: Annotated[dict[PosTenderKind, AccountNumber | None], enum_record(POS_TENDER_KINDS)] = OMIT
  revenue_accounts: Annotated[dict[Literal["25", "12", "6", "0"], AccountNumber | None], enum_record(_REVENUE_RATES)] = OMIT
  vat_accounts: Annotated[dict[Literal["25", "12", "6"], AccountNumber | None], enum_record(_VAT_RATES)] = OMIT
  tips_account: AccountNumber = OMIT
  rounding_account: AccountNumber = OMIT
  max_rounding: MaxRounding = OMIT


def resolve_pos_sales_settings(stored: Any) -> PosSalesSettings:
  """The stored settings merged over the defaults. A stored value that no longer validates (an older shape, a hand edit) falls
  back to the default for that key instead of breaking the day: the default is always a valid mapping."""
  source: Mapping[str, Any] = stored if isinstance(stored, dict) else {}
  merged = copy.deepcopy(DEFAULT_POS_SALES_SETTINGS)
  for name in _MAPS:
    stored_map = source.get(name)
    if not isinstance(stored_map, dict):
      continue
    target: dict[str, str | None] = merged[name]
    for key in target:
      if key in stored_map and (stored_map[key] is None or safe_parse(AccountNumber, stored_map[key]).success):
        target[key] = stored_map[key]
  for account in ("tips_account", "rounding_account"):
    if safe_parse(AccountNumber, source.get(account)).success:
      merged[account] = source[account]
  rounding = safe_parse(MaxRounding, source.get("max_rounding"))
  if rounding.success:
    merged["max_rounding"] = rounding.data
  return merged


def apply_pos_sales_settings_patch(current: PosSalesSettings, patch: PosSalesSettingsPatchSchema | Mapping[str, Any]) -> PosSalesSettings:
  """Apply a validated patch on top of the resolved settings."""
  given: dict[str, Any] = zod_output(patch)
  merged = copy.deepcopy(current)
  for name in _MAPS:
    merged[name].update(given.get(name) or {})
  for key in ("tips_account", "rounding_account", "max_rounding"):
    if given.get(key) is not None:
      merged[key] = given[key]
  return merged
