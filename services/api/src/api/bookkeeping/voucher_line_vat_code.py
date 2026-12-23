"""A konteringsrad's momskod (src/lib/bookkeeping/voucher-line-vat-code.ts, bookkeeping.api.16).

Ported early in part: the kinds and rates VoucherLineVatCodeSchema reads (platform.delta.03, stubs/platform.csv), and
what a momskod may be on an account (vatCodeRuleForAccount) with reverseChargeAccountConflict over it
(bookkeeping.api.15, for supplier_invoice_registration_lines). bookkeeping.api.16 ports the rest of the file.
"""

import math
import re
from collections.abc import Mapping
from typing import Any, Literal, NotRequired, TypedDict, get_args

from api.common.js_json import js_to_number
from api.money import to_double

type VoucherLineVatKind = Literal["eu_goods", "eu_services", "non_eu_services", "domestic_services"]
VOUCHER_LINE_VAT_KINDS: tuple[VoucherLineVatKind, ...] = get_args(VoucherLineVatKind.__value__)
VOUCHER_LINE_VAT_RATES: tuple[float, ...] = (0.25, 0.12, 0.06)

type ChartVatRow = Mapping[str, Any]
"""The chart_of_accounts columns the rule reads: {default_vat_treatment, default_vat_rate}."""


class VoucherLineVatCode(TypedDict):
  kind: VoucherLineVatKind
  rate: float


class VoucherLineVatCodeRule(TypedDict):
  """What a momskod may be on a line, decided by its account:

  - none: no momskod. Not a purchase cost account (BAS class 4-6), the 4598 offset itself, an account that reports
    another purchase box (trepartshandel ruta 37, the import basis ruta 50), or one whose own reverse-charge momskod
    carries no self-assessment rate.
  - fixed: the account reports its own ruta 20-24: a BAS basis account (4531 is tjänster utanför EU at 25 %) or a class
    4-6 account whose kontoplan momskod is a reverse-charge purchase. Box and rate are the account's (`code`, `box`): the
    momskod only adds the fiktiv moms beside it.
  - free: an ordinary cost account. Any kind and rate; the basis pair books the box."""

  mode: Literal["none", "free", "fixed"]
  code: NotRequired[VoucherLineVatCode]
  box: NotRequired[str]


class ReverseChargeAccountConflict(TypedDict):
  """Why a cost account cannot take a reverse-charge purchase: it is the basis pair's own offset 4598 (basis_offset), it
  declares the purchase in a box outside 20-24 (other_box, `box`), its reverse-charge momskod has no momssats of 25, 12
  or 6 % (no_rate), or it reports its own ruta 20-24 (`box`, for `kind`) and the stated kind names another
  (other_kind)."""

  reason: Literal["basis_offset", "other_box", "no_rate", "other_kind"]
  box: NotRequired[str]
  kind: NotRequired[VoucherLineVatKind]


# A purchase cost account: BAS class 4-6, the 4598 offset included.
_COST_ACCOUNT = re.compile(r"[4-6][0-9]{3}")


def _configured_treatment(row: ChartVatRow | None) -> str | None:
  """The row's momskod when it is one, as isAccountVatTreatment reads it (null is none)."""
  from api.vat import service as vat

  treatment = row.get("default_vat_treatment") if row else None
  return treatment if treatment is not None and vat.is_account_vat_treatment(treatment) else None


def _purchase_box(account_number: str, row: ChartVatRow | None) -> str | None:
  """The box a debit on the account reports, as the declaration resolves it: a configured momskod decides
  (resolve_vat_treatment_ruta), otherwise the fixed BAS map."""
  from api.vat import moms_box_mapping
  from api.vat import service as vat

  treatment = _configured_treatment(row)
  if treatment is not None:
    mapping = vat.resolve_vat_treatment_ruta(treatment, int(account_number[0]), account_number)  # type: ignore[arg-type]
    return mapping["box"] if mapping else None
  box = moms_box_mapping.get_box_for_account(account_number)
  return f"ruta{box}" if box else None


def _voucher_rate(rate: Any) -> float | None:
  number = math.nan if rate is None else (js_to_number(rate) if isinstance(rate, str) else to_double(rate))
  return number if number in VOUCHER_LINE_VAT_RATES else None


def _own_vat_code(account_number: str, row: ChartVatRow | None) -> VoucherLineVatCode | None:
  """The momskod an account with its own ruta 20-24 stands for: a configured reverse-charge purchase code at the rate the
  declaration buckets the account's basis at (the configured momssats, else the treatment's default), or an unconfigured
  BAS basis account read by its number."""
  from api.bookkeeping import vat_entries
  from api.reports.vat_filing_gate import rc_basis_account_rate
  from api.vat import service as vat

  treatment = _configured_treatment(row)
  if treatment is not None:
    # On a domestic account the kind only picks the 2647 input leg: the account reports its own ruta 23/24.
    kind = "domestic_services" if treatment == "reverse_charge_domestic" else vat_entries.REVERSE_CHARGE_TREATMENT_KINDS.get(treatment)
    if kind is None:
      return None
    configured = row.get("default_vat_rate") if row else None
    rate = _voucher_rate(configured if configured is not None else vat.default_rate_for_vat_treatment(treatment, int(account_number[0])))  # type: ignore[arg-type]
    return None if rate is None else {"kind": kind, "rate": rate}
  basis = vat_entries.reverse_charge_kind_for_basis_account(account_number)
  if basis is not None and (basis_rate := _voucher_rate(basis["rate"])) is not None:
    return {"kind": basis["kind"], "rate": basis_rate}
  # The basis accounts left are domestic goods (4415-4417, ruta 23): no producer kind of their own, and 2647 is still
  # their input leg.
  goods_rate = rc_basis_account_rate(account_number)
  return {"kind": "domestic_services", "rate": goods_rate} if goods_rate else None


def vat_code_rule_for_account(account_number: str, row: ChartVatRow | None) -> VoucherLineVatCodeRule:
  """vatCodeRuleForAccount: see VoucherLineVatCodeRule. `row` is the account's chart row, None when the chart holds
  none."""
  from api.bookkeeping.vat_entries import RC_BASIS_BOXES, RC_BASIS_OFFSET_ACCOUNT

  if _COST_ACCOUNT.fullmatch(account_number) is None or account_number == RC_BASIS_OFFSET_ACCOUNT:
    return {"mode": "none"}
  box = _purchase_box(account_number, row)
  if box is None:
    return {"mode": "free"}
  if box not in RC_BASIS_BOXES:
    return {"mode": "none"}
  code = _own_vat_code(account_number, row)
  return {"mode": "fixed", "code": code, "box": box} if code else {"mode": "none"}


def reverse_charge_account_conflict(
  account: str, row: ChartVatRow | None, stated_kind: VoucherLineVatKind | None = None
) -> ReverseChargeAccountConflict | None:
  """reverseChargeAccountConflict: why a reverse-charge purchase cannot be booked on `account`, or None when it can: an
  ordinary cost account, or one outside class 4-6, takes it with the basis pair, one with its own box without it.

  Only a `stated_kind` is compared, and by box, not by kind: an account for domestic goods (4415-4417) reports ruta 23
  under domestic_services, which names ruta 24, and no kind names ruta 23. Without one the account's own box is the
  purchase's."""
  from api.bookkeeping.vat_entries import RC_BASIS_BOXES, RC_BASIS_OFFSET_ACCOUNT, reverse_charge_kind_ruta

  rule = vat_code_rule_for_account(account, row)
  if rule["mode"] == "fixed":
    if stated_kind and reverse_charge_kind_ruta(stated_kind) != rule["box"]:
      return {"reason": "other_kind", "box": rule["box"], "kind": rule["code"]["kind"]}
    return None
  if rule["mode"] == "free" or _COST_ACCOUNT.fullmatch(account) is None:
    return None
  if account == RC_BASIS_OFFSET_ACCOUNT:
    return {"reason": "basis_offset"}
  # The rule's two other ways to none: a box outside 20-24, or one inside them with no own code (its momskod has no
  # Swedish rate).
  box = _purchase_box(account, row)
  return {"reason": "other_box", "box": box} if box and box not in RC_BASIS_BOXES else {"reason": "no_rate"}
