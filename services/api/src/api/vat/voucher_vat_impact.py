"""How a verifikat's lines move the momsdeklaration (src/lib/vat/voucher-vat-impact.ts), in part: the momsredovisning shapes
and the rutor change, ported early by vat.api.02 for filed_period_changes. The preview of a staged voucher
(voucherVatDeclarationImpact, previewVoucherVatDeclaration) comes with vat.api.03.

Which verifikat the declaration reads is decided in SQL, over posted verifikat only (vat_declaration_special_entries). The
per-verifikat part of that decision is restated here over a verifikat's own lines, with the account lists the app passes to
the SQL; a change to the shapes in SQL must change momsredovisning_shape_of_lines with it. The rutor a counted verifikat
moves come from vat_ruta_contributions, the fold the declaration files. The reports imports are on call: the common types
reach api.vat.service, which re-exports the shapes.
"""

from collections.abc import Collection, Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal

from api.money import ORE_ROUNDING_ACCOUNT, from_double, round_ore, to_double

type VoucherMomsredovisningShape = Literal["net_account_shape", "tax_account_shape"]

# Lines are {account_number, debit_amount, credit_amount}; account numbers are strings.
type VoucherImpactLine = Mapping[str, Any]


def _amount(value: Any) -> Decimal:
  """`Number(value) || 0`, on the decimals the amount is written with."""
  return from_double(to_double(value)) if value else Decimal(0)


def _side_of_line(line: VoucherImpactLine) -> Literal["debit", "credit"] | None:
  """The side a line stands on, as the SQL reads it: debit when debit exceeds credit, credit the other way round, none for
  a zero line."""
  debit, credit = _amount(line["debit_amount"]), _amount(line["credit_amount"])
  return "debit" if debit > credit else "credit" if debit < credit else None


def momsredovisning_shape_of_lines(lines: Sequence[VoucherImpactLine], tax_accounts: Sequence[str]) -> VoucherMomsredovisningShape | None:
  """momsredovisningShapeOfLines: the momsredovisning shape of a verifikat with these lines, or None when it is an ordinary
  verifikat the rutor read. The shape_flags predicates of vat_declaration_special_entries over one verifikat:

  - net shape: a line on a declaration account AND a line on 2650/1650, unless no declaration-account line stands against a
    2650/1650 line (one in debit, the other in credit) and a declaration line is a sales or purchase base (a declaration
    account outside 26xx, on a side): a sale or a purchase with a 2650/1650 line next to it, which the rutor read. Only 26xx
    declaration lines next to a same-side 2650/1650 line move VAT balances and keep the shape.
  - tax shape: a 26xx declaration line, a skattekonto line, no 2650/1650 line, and nothing else but 26xx, the skattekonto and
    3740.

  `tax_accounts` is skattekonto_shape_accounts for the company: 1630, plus 2012 for an enskild firma."""
  from api.reports.service import VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS
  from api.reports.vat_declaration import is_moms_account

  accounts = {line["account_number"] for line in lines}

  def stands(on: Collection[str], side: str) -> bool:
    return any(line["account_number"] in on and _side_of_line(line) == side for line in lines)

  if accounts.intersection(VAT_SETTLEMENT_NET_ACCOUNTS):
    if not accounts.intersection(VAT_ACCOUNTS):
      return None
    against = (stands(VAT_ACCOUNTS, "debit") and stands(VAT_SETTLEMENT_NET_ACCOUNTS, "credit")) or (
      stands(VAT_ACCOUNTS, "credit") and stands(VAT_SETTLEMENT_NET_ACCOUNTS, "debit")
    )
    base_accounts = [a for a in VAT_ACCOUNTS if not is_moms_account(a)]
    base_line = stands(base_accounts, "debit") or stands(base_accounts, "credit")
    return "net_account_shape" if against or not base_line else None

  moms_declaration_line = any(is_moms_account(a) for a in accounts.intersection(VAT_ACCOUNTS))
  tax_line = bool(accounts.intersection(tax_accounts))
  other_line = any(not is_moms_account(a) and a not in tax_accounts and a != ORE_ROUNDING_ACCOUNT for a in accounts)
  return "tax_account_shape" if moms_declaration_line and tax_line and not other_line else None


def rutor_change_of_lines(lines: Sequence[VoucherImpactLine], dynamic_vat_accounts: Mapping[str, Any] | None = None) -> dict[str, Decimal]:
  """rutorChangeOfLines: how much each ruta moves when the declaration reads these lines, signed as filed (ruta 49 positive
  = more moms att betala). Only the rutor that move; empty when the lines touch no ruta account. `dynamic_vat_accounts` is
  the company's own classification (fetch_dynamic_vat_accounts)."""
  from api.reports.vat_declaration import RUTA_49_TERMS, vat_ruta_contributions

  totals: dict[str, dict[str, Decimal]] = {}
  for line in lines:
    t = totals.setdefault(line["account_number"], {"debit": Decimal(0), "credit": Decimal(0)})
    t["debit"] = round_ore(t["debit"] + _amount(line["debit_amount"]))
    t["credit"] = round_ore(t["credit"] + _amount(line["credit_amount"]))

  change: dict[str, Decimal] = {}
  for contribution in vat_ruta_contributions(totals, dynamic_vat_accounts):
    change[contribution["box"]] = change.get(contribution["box"], Decimal(0)) + contribution["amount"]
  change["ruta49"] = sum((sign * change.get(box, Decimal(0)) for box, sign in RUTA_49_TERMS), Decimal(0))
  return {box: amount for box, amount in change.items() if amount != 0}
