"""How an SIE file's own vouchers report the reverse-charge basis of the purchases on each cost account (crm#1096; port of
src/lib/import/rc-basis-pairs.ts).

The momsdeklaration reads ruta 20-24 from the BAS basis accounts by number and from every class 4-6 account whose momskod
is a reverse-charge purchase. A source system reports a purchase either way: on the cost account itself, or on a separate
pair beside it, the basis on a 44xx/45xx account and its offset on 4598 or the chart's own 4599. The import turns a source
code or an account label into a momskod, and on a cost account beside such a pair that momskod reports each of those
purchases a second time. Only where the pair itself reports ruta 20-24, though: an import's tullvärde on 4545 (ruta 50) and
a group account such as 4500 that no box reads have the same shape. That depends on the momskod each leg gets here, which
only the mapping set knows, so the evidence keeps each set of legs apart and rc_basis_pair_finding judges them once it is
known.

Only the vouchers say which way the source reported, and that can change within a year. A momskod is account-wide, so the
evidence keeps both how often the account stands beside a pair and when the latest voucher of each kind is dated: the
periods still to be declared from here are the latest ones.

Evidence travels to the web on its mapping (`rcBasisPair`), under its TS keys: `{pairs: [{legs, offsets, vouchers, lastAt,
lastSelfAssessedAt?}], ownBasisLastAt?}`, dates in epoch milliseconds."""

import math
import re
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, date, datetime
from typing import Any, NotRequired, TypedDict

from api.bookkeeping.vat_entries import is_reverse_charge_basis_account
from api.money import js_math_round, to_double

# The offset leg of a basis pair: BAS 4598, or a chart's own 4599. No basis account ends in 9x.
_OFFSET_ACCOUNT = re.compile(r"4[45]9[0-9]")
# BAS groups 44 and 45, where a chart keeps any basis accounts of its own (a 4505 paired with 4599). A candidate only: it
# counts where its momskod reports ruta 20-24.
_RC_PURCHASE_GROUP = re.compile(r"4[45][0-9]{2}")
_COST_CLASSES = re.compile(r"[456][0-9]{3}")
# Utgående moms on a reverse-charge purchase, rutor 30-32.
_RC_OUTPUT_VAT_ACCOUNTS = frozenset({"2614", "2624", "2634"})


class RcBasisPairShape(TypedDict):
  """One set of basis legs a file's vouchers book beside a cost account."""

  legs: list[str]
  offsets: list[str]
  vouchers: int
  lastAt: int
  # The latest date among those that also book reverse-charge output VAT. Where the legs report nothing in ruta 20-24, such
  # a purchase is reported by the account's momskod alone.
  lastSelfAssessedAt: NotRequired[int]


class RcBasisPairEvidence(TypedDict):
  pairs: list[RcBasisPairShape]
  # The latest voucher that reports the basis on the account itself: reverse-charge output VAT and no pair at all.
  ownBasisLastAt: NotRequired[int]


class RcBasisPairFinding(TypedDict):
  """What an account's evidence amounts to, counting only pairs that report ruta 20-24."""

  accounts: list[str]
  vouchers: int
  # Whether the latest of them is at least as recent as the latest voucher whose basis only the account itself can report:
  # the way the file ends up reporting, which the periods still to be declared follow.
  latest: bool


def _is_offset(account: str) -> bool:
  return _OFFSET_ACCOUNT.fullmatch(account) is not None


def _is_cost_account(account: str) -> bool:
  """An account whose momskod could report a reverse-charge basis. The BAS basis accounts report theirs by number."""
  return _COST_CLASSES.fullmatch(account) is not None and not is_reverse_charge_basis_account(account) and not _is_offset(account)


def _sign(ore: float) -> int:
  return (ore > 0) - (ore < 0)


def _net_in_ore(voucher: Mapping[str, Any]) -> dict[str, float]:
  net: dict[str, float] = {}
  for line in voucher["lines"]:
    net[line["account"]] = net.get(line["account"], 0) + js_math_round(to_double(line["amount"]) * 100)
  return net


def _epoch_ms(day: date | str) -> int:
  parsed = date.fromisoformat(str(day)[:10])
  return int(datetime(parsed.year, parsed.month, parsed.day, tzinfo=UTC).timestamp()) * 1000


def _basis_legs(net: Mapping[str, float], offset: float) -> list[str] | None:
  """The accounts opposite the offset that balance it to the öre, among the BAS basis accounts first and in the whole
  44xx/45xx range only when those do not. None when nothing balances it, which is also what a cost line that cannot be told
  from a leg gives: the voucher is then no evidence either way."""

  def balancing(is_leg: Callable[[str], bool]) -> list[str] | None:
    legs = {account: ore for account, ore in net.items() if _sign(ore) == -_sign(offset) and not _is_offset(account) and is_leg(account)}
    return sorted(legs) if sum(legs.values()) + offset == 0 else None

  by_number = balancing(is_reverse_charge_basis_account)
  if by_number is not None:
    return by_number
  return balancing(lambda account: is_reverse_charge_basis_account(account) or _RC_PURCHASE_GROUP.fullmatch(account) is not None)


def rc_basis_pairs_by_account(vouchers: Iterable[Mapping[str, Any]]) -> dict[str, RcBasisPairEvidence]:
  """rcBasisPairsByAccount: the cost accounts the parsed file's vouchers book beside a separate basis pair. A cost account
  stands beside the pair when it sits on the basis legs' side of a voucher whose offset those legs balance. It carries its
  own basis when its voucher books utgående moms on a reverse-charge purchase on the other side and neither an offset nor a
  BAS basis account beside it."""
  beside: dict[str, dict[tuple[str, ...], RcBasisPairShape]] = {}
  own_basis_last_at: dict[str, int] = {}
  for voucher in vouchers:
    net = _net_in_ore(voucher)
    at = _epoch_ms(voucher["date"])
    offsets = sorted(account for account, ore in net.items() if _is_offset(account) and ore != 0)
    offset = sum(net[account] for account in offsets)
    rc_output = sum(ore for account, ore in net.items() if account in _RC_OUTPUT_VAT_ACCOUNTS)

    if offset == 0:
      purchase_side = -_sign(rc_output)
      # A BAS basis account beside the cost reports the basis by number.
      if rc_output == 0 or any(is_reverse_charge_basis_account(account) and _sign(ore) == purchase_side for account, ore in net.items()):
        continue
      for account, ore in net.items():
        if _is_cost_account(account) and _sign(ore) == purchase_side:
          own_basis_last_at[account] = max(at, own_basis_last_at.get(account, at))
      continue

    legs = _basis_legs(net, offset)
    if not legs:
      continue
    # The purchase is self-assessed in this voucher: output VAT on the offset's side.
    self_assessed = _sign(rc_output) == _sign(offset)
    for account, ore in net.items():
      if not _is_cost_account(account) or account in legs or _sign(ore) != -_sign(offset):
        continue
      shape = beside.setdefault(account, {}).setdefault((*legs, "/", *offsets), {"legs": legs, "offsets": offsets, "vouchers": 0, "lastAt": at})
      shape["vouchers"] += 1
      shape["lastAt"] = max(shape["lastAt"], at)
      if self_assessed:
        shape["lastSelfAssessedAt"] = max(shape.get("lastSelfAssessedAt", at), at)

  evidence: dict[str, RcBasisPairEvidence] = {}
  for account, shapes in beside.items():
    evidence[account] = {"pairs": list(shapes.values())}
    if account in own_basis_last_at:
      evidence[account]["ownBasisLastAt"] = own_basis_last_at[account]
  return evidence


def rc_basis_pair_finding(evidence: RcBasisPairEvidence | None, leg_reports: Callable[[str], bool]) -> RcBasisPairFinding | None:
  """rcBasisPairFinding: the evidence once it is known which legs report ruta 20-24, or None when no pair beside the
  account does. A pair counts only when every leg reports: then it carries the whole basis and a reverse-charge momskod on
  the account would carry it again. Where a leg reports elsewhere or nowhere the pair is no evidence, and a self-assessed
  purchase beside it is one more whose basis only the account's momskod reports."""
  if not evidence:
    return None
  reporting = [pair for pair in evidence["pairs"] if all(map(leg_reports, pair["legs"]))]
  if not reporting:
    return None
  own_basis_last_at = max(
    evidence.get("ownBasisLastAt", -math.inf),
    *(pair.get("lastSelfAssessedAt", -math.inf) for pair in evidence["pairs"] if pair not in reporting),
    -math.inf,
  )
  return {
    "accounts": sorted({account for pair in reporting for account in (*pair["legs"], *pair["offsets"])}),
    "vouchers": sum(pair["vouchers"] for pair in reporting),
    "latest": max(pair["lastAt"] for pair in reporting) >= own_basis_last_at,
  }
