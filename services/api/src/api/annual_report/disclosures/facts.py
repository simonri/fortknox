"""What the books say that a disclosure requirement needs to know (src/lib/bokslut/arsredovisning/disclosures/facts.ts):
balances at year end on a few BAS ranges, the kinds of equity movements of the year, and the asset register. Pure: the report
build collects the inputs. A requirement that reads an optional field treats a missing one as "not known from the books" and
asks the user instead."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, NamedTuple

from api.annual_report.equity_kinds import EquityMovementKind
from api.annual_report.trial_balance import TrialBalanceRow, amount, net
from api.annual_report.types import EquitySpecification
from api.money import js_math_round, to_double
from api.reports.income_definitions import AccountRange
from api.reports.sign_reclassification import is_in_ranges

type DevelopmentModel = Literal["aktiveringsmodellen", "kostnadsforingsmodellen"]

_ZERO = Decimal(0)
_HALF_ORE = Decimal("0.005")


class DeferredTaxInBooks(NamedTuple):
  asset: int
  liability: int
  expense: int


@dataclass(frozen=True)
class DisclosureFacts:
  # 1070-1079 at year end (debit-positive, kronor).
  goodwill: int = 0
  # 1010-1019 at year end.
  capitalized_development: int = 0
  # 1400-1469 and 1490-1499 at year end.
  inventory: int = 0
  # Pågående arbeten: 1470-1479 (asset) and 2430-2439 (liability), absolute sum.
  contracts_in_progress: int = 0
  # 1360-1369 and 1685 at year end: loans to owners or närstående.
  shareholder_loans: int = 0
  # Egna aktier (2094) held or moved during the year.
  own_shares: bool = False
  # Deferred tax in the books: 1370-1379, 2240-2249, 8940-8949 (any balance or activity).
  deferred_tax_in_books: DeferredTaxInBooks = DeferredTaxInBooks(0, 0, 0)
  # Buildings or land improvements: 1110-1119, 1150-1159, or register categories building / land_improvement.
  building_assets: bool = False
  # A register asset split into K3 components.
  component_assets: bool = False
  # Any finansiell anläggningstillgång (13xx) at the start or end of the year.
  financial_fixed_assets: bool = False
  # Immateriella or materiella anläggningstillgångar (1000-1299) in the ledger at the start or end of the year.
  fixed_assets_in_ledger: bool = False
  # The ÅRL 5:8 roll-forward note was printed from the asset register.
  fixed_asset_note_from_register: bool = False
  # Fond för verkligt värde (2096) held or moved.
  fair_value_reserve: bool = False
  # Uppskrivningsfond (2085) changed during the year.
  revaluation_reserve_changed: bool = False
  # Kinds of equity movements of the year (equity_specification.py).
  equity_kinds: Sequence[EquityMovementKind] = ()
  # Equity verifikat the ledger could not classify.
  equity_unclassified: Sequence[Mapping[str, Any]] = ()
  # Eget kapital below half the registered aktiekapital (ABL 25 kap. 13 §).
  equity_below_half_share_capital: bool = False
  # The company is a publikt aktiebolag (profile answer, None unanswered).
  public_company: bool | None = None
  # K3 18.7: the model the company chose for internally generated intangibles.
  development_model: DevelopmentModel | None = None


def _r(start: str, end: str) -> AccountRange:
  return AccountRange(start, end)


def _closing_net(rows: Iterable[TrialBalanceRow], *ranges: AccountRange) -> int:
  total = sum((net(row, "closing") for row in rows if is_in_ranges(row["account_number"], ranges)), _ZERO)
  return int(js_math_round(to_double(total)))


_SIDES = tuple(f"{side}_{column}" for side in ("opening", "period", "closing") for column in ("debit", "credit"))


def _any_activity(rows: Iterable[TrialBalanceRow], *ranges: AccountRange) -> bool:
  return any(is_in_ranges(row["account_number"], ranges) and any(abs(amount(row, side)) >= _HALF_ORE for side in _SIDES) for row in rows)


def collect_disclosure_facts(
  *,
  tb_full_rows: Sequence[TrialBalanceRow],
  assets: Iterable[Mapping[str, Any]],
  equity_specification: EquitySpecification | None,
  equity_below_half_share_capital: bool,
  public_company: bool | None,
  fixed_asset_note_from_register: bool,
  development_model: DevelopmentModel | None = None,
) -> DisclosureFacts:
  """`tb_full_rows` is the year's FULL trial balance; `fixed_asset_note_from_register`: the roll-forward note on immateriella and
  materiella anläggningstillgångar was printed."""
  rows = tb_full_rows
  posts = equity_specification["current"]["posts"] if equity_specification else []
  revaluation = next((post for post in posts if post["concept"] == "Uppskrivningsfond"), None)
  live_assets = [asset for asset in assets if not asset["disposed_at"]]
  return DisclosureFacts(
    goodwill=_closing_net(rows, _r("1070", "1079")),
    capitalized_development=_closing_net(rows, _r("1010", "1019")),
    inventory=_closing_net(rows, _r("1400", "1469"), _r("1490", "1499")),
    contracts_in_progress=abs(_closing_net(rows, _r("1470", "1479"))) + abs(_closing_net(rows, _r("2430", "2439"))),
    shareholder_loans=_closing_net(rows, _r("1360", "1369"), _r("1685", "1685")),
    own_shares=_any_activity(rows, _r("2094", "2094")),
    deferred_tax_in_books=DeferredTaxInBooks(
      asset=_closing_net(rows, _r("1370", "1379")),
      liability=-_closing_net(rows, _r("2240", "2249")),
      expense=1 if _any_activity(rows, _r("8940", "8949")) else 0,
    ),
    building_assets=_any_activity(rows, _r("1110", "1119"), _r("1150", "1159"))
    or any(asset["category"] in ("building", "land_improvement") for asset in live_assets),
    component_assets=any(isinstance(components := asset.get("k3_components"), list) and components for asset in live_assets),
    financial_fixed_assets=_any_activity(rows, _r("1300", "1399")),
    fixed_assets_in_ledger=any(
      "1000" <= row["account_number"] <= "1299" and (abs(net(row, "opening")) >= _HALF_ORE or abs(net(row, "closing")) >= _HALF_ORE) for row in rows
    ),
    fixed_asset_note_from_register=fixed_asset_note_from_register,
    fair_value_reserve=_any_activity(rows, _r("2096", "2096")),
    revaluation_reserve_changed=revaluation is not None and revaluation["opening"] != revaluation["closing"],
    equity_kinds=equity_specification["kinds"] if equity_specification else [],
    equity_unclassified=equity_specification["current"]["unclassified"] if equity_specification else [],
    equity_below_half_share_capital=equity_below_half_share_capital,
    public_company=public_company,
    development_model=development_model,
  )


class TemporaryDifferenceSignals(NamedTuple):
  booked: list[str]
  hints: list[str]


def temporary_difference_signals(facts: DisclosureFacts) -> TemporaryDifferenceSignals:
  """Signals in the books of temporary differences beyond obeskattade reserver (K3 29), which the K3 document does not account
  for yet. Swedish, one per signal:
    - booked: deferred tax is recorded (1370, 2240, 8940): the document cannot carry it, so the report fails closed
      (AR-K3-TEMPORARY-DIFFERENCES-UNSUPPORTED);
    - hints: assets that often carry temporary differences (buildings, component depreciation), shown with the profile question
      the user answers (has_other_temporary_differences)."""
  deferred = facts.deferred_tax_in_books
  booked = [
    text
    for holds, text in (
      (deferred.asset, "uppskjuten skattefordran är bokförd (konto 1370)"),
      (deferred.liability, "uppskjuten skatteskuld är bokförd (konto 2240)"),
      (deferred.expense, "uppskjuten skatt är bokförd i resultaträkningen (konto 8940)"),
    )
    if holds
  ]
  hints = [
    text
    for holds, text in (
      (facts.building_assets, "företaget har byggnader eller markanläggningar"),
      (facts.component_assets, "anläggningsregistret har tillgångar med komponentavskrivning"),
    )
    if holds
  ]
  return TemporaryDifferenceSignals(booked, hints)
