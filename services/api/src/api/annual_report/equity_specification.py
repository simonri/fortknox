"""The specification of changes in equity (ÅRL 6 kap. 2 § andra stycket, K3 punkt 6.3 a-e;
src/lib/bokslut/arsredovisning/equity-specification.ts): one builder, from the year's real ledger movements.

Each verifikat that touches an equity account is classified by the accounts it moves and by its counter-accounts, so an
aktieägartillskott, an omföring or a correction booked against balanserat resultat is shown as what it is.

The result is keyed by concept (the BR post: 'Aktiekapital', 'BalanseratResultat', ...) and by movement kind
(EquityMovementKind), never by label or account, so other documents can map it: the K2 and K3 iXBRL equity tables, and an
ekonomisk förening's insatser.

Every amount is in öre, credit-positive (an increase of equity is > 0). The closing of every post is the balance sheet's own
figure for that post: equity_specification_issues fails loudly when the two drift apart.

What the ledger cannot tell: there is no tag in the books for an error correction or a retroactive change of accounting
principle booked against equity (K3 6.3 b), and no tag for most other direct-to-equity items. Such a verifikat lands in
'ovrigt' with a warning naming it; the user classifies it (overrides, keyed by journal entry id), and nothing is guessed.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.annual_report import repository
from api.annual_report.equity_kinds import EQUITY_MOVEMENT_KINDS, EquityFramework, EquityMovementKind, equity_movement_label
from api.annual_report.ixbrl.k2_mapper import BR_SECTION_CONCEPTS, K2LegalForm, K2MappingResult, YearField, k2_br_mappings_for
from api.annual_report.ixbrl.whole_kronor import round_whole
from api.annual_report.trial_balance import TrialBalanceRow, net
from api.annual_report.types import EquityPostYear, EquitySpecification, EquitySpecificationYear, ReportPeriod
from api.bookkeeping.entry_lines import AccountLinesEntry, fetch_entries_with_account_lines
from api.common.format import intl_decimal
from api.money import Number, from_double, is_zero_ore, js_math_round, round_ore, sum_ore, to_double
from api.reports.income_definitions import AccountRange
from api.reports.sign_reclassification import is_in_ranges

type Movements = dict[EquityMovementKind, Decimal]
type Placement = Literal["management_report", "separate_statement"]
# The user's classification of a verifikat the ledger cannot classify, by journal entry id.
type EquityMovementOverrides = Mapping[str, EquityMovementKind]

_ZERO = Decimal(0)


@dataclass(frozen=True)
class EquityPostDefinition:
  """One equity post of the balance sheet."""

  # The BR concept the post is mapped to (the key the closing ties to).
  concept: str
  label: str
  bound: bool
  # Its BAS accounts.
  ranges: tuple[AccountRange, ...]


# Labels of the equity posts, as the balance sheet prints them.
EQUITY_POST_LABELS = {
  "Aktiekapital": "Aktiekapital",
  "EjRegistreratAktiekapital": "Ej registrerat aktiekapital",
  "Medlemsinsatser": "Medlemsinsatser",
  "Forlagsinsatser": "Förlagsinsatser",
  "OverkursfondBunden": "Bunden överkursfond",
  "Uppskrivningsfond": "Uppskrivningsfond",
  "Reservfond": "Reservfond",
  "FondUtvecklingsutgifter": "Fond för utvecklingsutgifter",
  "Overkursfond": "Fri överkursfond",
  "FondVerkligtVarde": "Fond för verkligt värde",
  "BalanseratResultat": "Balanserat resultat",
  "AretsResultatEgetKapital": "Årets resultat",
}

_RESULT = "AretsResultatEgetKapital"
_RETAINED = "BalanseratResultat"


def k2_equity_posts(legal_form: K2LegalForm) -> list[EquityPostDefinition]:
  """The equity posts of the K2 balance sheet for a legal form: the same concepts and BAS ranges
  map_trial_balances_to_k2 reads, so each post's closing is the balance sheet's figure by construction. The K3
  presentation layer passes its own list (own posts for 2089 and 2096)."""
  ranges = {mapping.concept: mapping.ranges for mapping in k2_br_mappings_for(legal_form)}
  return [
    EquityPostDefinition(concept, EQUITY_POST_LABELS[concept], bound, ranges[concept])
    for bound, section in ((True, "bundet_eget_kapital"), (False, "fritt_eget_kapital"))
    for concept in BR_SECTION_CONCEPTS[section]
    if concept in ranges
  ]


def equity_account_numbers(posts: Sequence[EquityPostDefinition]) -> list[str]:
  """Every four-digit account the posts cover (the ledger read filters by exact numbers)."""
  return sorted({str(number) for post in posts for start, end in post.ranges for number in range(int(start), int(end) + 1)})


@dataclass(frozen=True)
class EquityEntryLine:
  account_number: str
  debit: Number
  credit: Number


@dataclass(frozen=True)
class EquityEntry:
  """A verifikat that touches equity, with every one of its lines."""

  id: str
  voucher: str | None
  entry_date: str
  description: str | None
  source_type: str | None
  reverses_id: str | None
  lines: Sequence[EquityEntryLine]


@dataclass(frozen=True)
class EquityYearInput:
  fiscal_period_id: str
  name: str
  period_start: str
  period_end: str
  # The year's FULL trial balance (closing entry included): IB and UB per account.
  tb_rows: Sequence[TrialBalanceRow]
  # The year's verifikat that touch equity, the ingående balans verifikat excluded.
  entries: Sequence[EquityEntry]
  # The balance sheet's closing per concept for this year (the mapping). When the mapper presents something the books do
  # not hold (a comparison year never closed here: its result derived from the income statement), the difference is shown as
  # the year's result and an omföring, marked derived.
  balance_sheet_closing: Mapping[str, Decimal] | None = None


# BAS 2093 Erhållna aktieägartillskott: the account a tillskott is booked to.
_SHAREHOLDER_CONTRIBUTION = (AccountRange("2093", "2093"),)
# BAS 2094 Egna aktier: a purchase of own shares is a value transfer to owners.
_OWN_SHARES = (AccountRange("2094", "2094"),)
# BAS 2092 Mottagna/lämnade koncernbidrag (equity-booked, pre-K3 practice).
_GROUP_CONTRIBUTION = (AccountRange("2092", "2092"),)
# BAS 2898 Outtagen vinstutdelning: the dividend liability.
_DIVIDEND_LIABILITY = (AccountRange("2898", "2898"),)
# Where a paid dividend or a repaid contribution goes: bank, the dividend liability, the shareholder loan.
_OWNER_SETTLEMENT = (AccountRange("1900", "1999"), AccountRange("2890", "2899"))
# Anläggningstillgångar: the counter side of an uppskrivning.
_FIXED_ASSETS = (AccountRange("1000", "1399"),)

_SHARE_ISSUE_CONCEPTS = {"Aktiekapital", "EjRegistreratAktiekapital", "OverkursfondBunden", "Overkursfond"}
_MEMBER_CAPITAL_CONCEPTS = {"Medlemsinsatser", "Forlagsinsatser"}
_FREE_CONCEPTS = {_RETAINED, _RESULT, "Overkursfond"}


@dataclass(frozen=True)
class _EntryAnalysis:
  # Net credit per concept on the equity lines.
  by_concept: dict[str, Decimal]
  # Net credit per equity account.
  by_account: dict[str, Decimal]
  # The accounts of the other lines that move anything.
  counter_accounts: list[str]
  # Net effect on equity (credit-positive).
  equity_net: Decimal


def _post_of(account: str, posts: Sequence[EquityPostDefinition]) -> EquityPostDefinition | None:
  return next((post for post in posts if is_in_ranges(account, post.ranges)), None)


def _amount(value: Number | None) -> Decimal:
  return from_double(to_double(value)) if value else _ZERO


def _analyse(entry: EquityEntry, posts: Sequence[EquityPostDefinition]) -> _EntryAnalysis | None:
  by_concept: dict[str, Decimal] = {}
  by_account: dict[str, Decimal] = {}
  counter: list[str] = []
  for line in entry.lines:
    moved = round_ore(_amount(line.credit) - _amount(line.debit))
    post = _post_of(line.account_number, posts)
    if post:
      by_concept[post.concept] = round_ore(by_concept.get(post.concept, _ZERO) + moved)
      by_account[line.account_number] = round_ore(by_account.get(line.account_number, _ZERO) + moved)
    elif not is_zero_ore(moved):
      counter.append(line.account_number)
  if not by_concept:
    return None
  return _EntryAnalysis(by_concept, by_account, counter, sum_ore(by_concept.values()))


def _internal_kind(by_concept: Mapping[str, Decimal]) -> EquityMovementKind:
  """The kind of a purely internal transfer between equity posts."""
  moved = {concept: amount for concept, amount in by_concept.items() if not is_zero_ore(amount)}
  # Last year's result leaves Årets resultat for the free posts: the disposition the stämma decided (balanseras i ny
  # räkning).
  if _RESULT in moved and moved.keys() <= _FREE_CONCEPTS:
    return "resultatdisposition"
  # Share capital credited from other equity: a fondemission.
  if by_concept.get("Aktiekapital", _ZERO) > 0 and all(concept == "Aktiekapital" or amount < 0 for concept, amount in moved.items()):
    return "fondemission"
  return "omforing"


def _external_kind(analysis: _EntryAnalysis) -> EquityMovementKind:
  """The kind of the part of a verifikat that moves equity against other accounts."""
  by_concept, counter = analysis.by_concept, analysis.counter_accounts

  def moves(ranges: Sequence[AccountRange], sign: int) -> bool:
    return any(is_in_ranges(account, ranges) and amount * sign > 0 and not is_zero_ore(amount) for account, amount in analysis.by_account.items())

  def counter_only_in(ranges: Sequence[AccountRange]) -> bool:
    return bool(counter) and all(is_in_ranges(account, ranges) for account in counter)

  # The year's result: the result accounts (class 3-8, the 899x omföring included) closed against Årets resultat.
  if counter and all("3" <= account[:1] <= "8" for account in counter) and by_concept.keys() == {_RESULT}:
    return "arets_resultat"
  if moves(_GROUP_CONTRIBUTION, 1) or moves(_GROUP_CONTRIBUTION, -1):
    return "ovriga_direkt_mot_eget_kapital"
  if "FondVerkligtVarde" in by_concept:
    return "verkligt_varde"
  revaluation = by_concept.get("Uppskrivningsfond", _ZERO)
  if analysis.equity_net > 0:
    if moves(_SHAREHOLDER_CONTRIBUTION, 1):
      return "aktieagartillskott"
    if any(concept in _MEMBER_CAPITAL_CONCEPTS and amount > 0 for concept, amount in by_concept.items()):
      return "insatser_inbetalda"
    if any(concept in _SHARE_ISSUE_CONCEPTS and amount > 0 for concept, amount in by_concept.items()):
      return "nyemission"
    return "uppskrivning" if revaluation > 0 and counter_only_in(_FIXED_ASSETS) else "ovrigt"
  # Equity decreases.
  if any(is_in_ranges(account, _DIVIDEND_LIABILITY) for account in counter):
    return "utdelning"
  if moves(_SHAREHOLDER_CONTRIBUTION, -1) and counter_only_in(_OWNER_SETTLEMENT):
    return "aterbetalt_tillskott"
  if any(concept in _MEMBER_CAPITAL_CONCEPTS and amount < 0 for concept, amount in by_concept.items()):
    return "insatser_aterbetalda"
  if moves(_OWN_SHARES, -1):
    return "andra_vardeoverforingar"
  if revaluation < 0 and counter_only_in(_FIXED_ASSETS):
    return "uppskrivning"
  # Free equity paid out to the owner (bank, the dividend liability or the shareholder loan): a dividend paid without
  # passing 2898.
  free_only = all(is_zero_ore(amount) or concept in _FREE_CONCEPTS for concept, amount in by_concept.items())
  return "utdelning" if free_only and counter_only_in(_OWNER_SETTLEMENT) else "ovrigt"


def _classify_entry(analysis: _EntryAnalysis, forced: EquityMovementKind | None) -> list[tuple[str, EquityMovementKind, Decimal]]:
  """Split a verifikat into movements per concept and kind. The part that moves equity against other accounts (equity_net)
  is attributed to the posts that moved in that direction, largest first; the rest is an internal transfer."""
  out: list[tuple[str, EquityMovementKind, Decimal]] = []
  remaining = dict(analysis.by_concept)
  if not is_zero_ore(analysis.equity_net):
    kind = forced or _external_kind(analysis)
    direction = 1 if analysis.equity_net > 0 else -1
    left = abs(analysis.equity_net)
    candidates = sorted(((c, a) for c, a in remaining.items() if a * direction > 0), key=lambda item: -abs(item[1]))
    for concept, amount in candidates:
      if left <= 0:
        break
      take = round_ore(min(abs(amount), left))
      out.append((concept, kind, direction * take))
      remaining[concept] = round_ore(amount - direction * take)
      left = round_ore(left - take)
  internal = {concept: amount for concept, amount in remaining.items() if not is_zero_ore(amount)}
  if internal:
    kind = forced if forced and is_zero_ore(analysis.equity_net) else _internal_kind(internal)
    out += [(concept, kind, amount) for concept, amount in internal.items()]
  return out


def _add_movement(target: Movements, kind: EquityMovementKind, amount: Decimal) -> None:
  total = round_ore(target.get(kind, _ZERO) + amount)
  if is_zero_ore(total):
    target.pop(kind, None)
  else:
    target[kind] = total


def _format_kr(amount: Number) -> str:
  return f"{intl_decimal(js_math_round(to_double(amount)))} kr"


def _sum_movements(posts: Sequence[EquityPostYear]) -> Movements:
  totals: Movements = {}
  for post in posts:
    for kind, moved in post["movements"].items():
      _add_movement(totals, kind, moved)  # type: ignore[arg-type]
  return totals


def compute_equity_specification_year(
  posts: Sequence[EquityPostDefinition], year: EquityYearInput, overrides: EquityMovementOverrides, warnings: list[str]
) -> EquitySpecificationYear:
  """One year of the specification, pure. Opening and closing per post from the trial balance; movements from the
  verifikat; whatever the verifikat do not explain (it should be nothing) lands in 'ovrigt' with a warning."""
  opening: dict[str, Decimal] = {}
  booked: dict[str, Decimal] = {}
  for row in year.tb_rows:
    post = _post_of(row["account_number"], posts)
    if post:
      opening[post.concept] = round_ore(opening.get(post.concept, _ZERO) + round_ore(-net(row, "opening")))
      booked[post.concept] = round_ore(booked.get(post.concept, _ZERO) + round_ore(-net(row, "closing")))

  movements: dict[str, Movements] = {post.concept: {} for post in posts}
  kind_by_entry: dict[str, EquityMovementKind] = {}
  unclassified: list[dict[str, Any]] = []
  user_classified: list[dict[str, Any]] = []
  # Originals before their storno, so a reversal takes the kind of what it reverses.
  for entry in sorted(year.entries, key=lambda e: (bool(e.reverses_id), e.entry_date)):
    analysis = _analyse(entry, posts)
    if not analysis:
      continue
    user_kind = overrides.get(entry.id)
    parts = _classify_entry(analysis, user_kind or (kind_by_entry.get(entry.reverses_id) if entry.reverses_id else None))
    for concept, kind, amount in parts:
      _add_movement(movements[concept], kind, amount)
    described = {
      "journal_entry_id": entry.id,
      "voucher": entry.voucher,
      "entry_date": entry.entry_date,
      "description": entry.description,
      "amount": analysis.equity_net,
      "concepts": list(analysis.by_concept),
    }
    if user_kind:
      user_classified.append({**described, "kind": user_kind})
    kinds = [kind for _, kind, _ in parts]
    external = (kind for kind in kinds if kind not in ("resultatdisposition", "omforing", "fondemission"))
    kind_by_entry[entry.id] = next(external, kinds[0] if kinds else "omforing")
    if "ovrigt" in kinds:
      unclassified.append(described)

  # What the balance sheet presents beyond the books (a comparison year never closed here): the total is the year's result,
  # shown on Årets resultat; a shift between posts is an omföring against Årets resultat.
  derived = False
  if year.balance_sheet_closing is not None:
    total_diff = _ZERO
    for post in posts:
      presented = year.balance_sheet_closing.get(post.concept)
      if presented is None:
        continue
      diff = round_ore(presented - booked.get(post.concept, _ZERO))
      # Under a krona is the balance sheet's rounding to whole kronor, which _present_year absorbs; only a real gap is
      # derived.
      if abs(diff) < 1:
        continue
      derived = True
      total_diff = round_ore(total_diff + diff)
      if post.concept != _RESULT:
        _add_movement(movements[post.concept], "omforing", diff)
        _add_movement(movements.get(_RESULT, {}), "omforing", -diff)
      booked[post.concept] = presented
    if derived and _RESULT in movements:
      _add_movement(movements[_RESULT], "arets_resultat", total_diff)

  post_years: list[EquityPostYear] = []
  for post in posts:
    post_opening, closing, moved = opening.get(post.concept, _ZERO), booked.get(post.concept, _ZERO), movements[post.concept]
    residual = round_ore(closing - post_opening - sum_ore(moved.values()))
    if not is_zero_ore(residual):
      _add_movement(moved, "ovrigt", residual)
      warnings.append(
        f"{post.label} ({year.name}): {_format_kr(residual)} av årets förändring kunde inte knytas till något verifikat och visas som Övriga "
        + "förändringar. Kontrollera bokföringen av eget kapital."
      )
    if not (is_zero_ore(post_opening) and is_zero_ore(closing) and not moved):
      post_years.append(
        {"concept": post.concept, "label": post.label, "bound": post.bound, "opening": post_opening, "movements": moved, "closing": closing}  # type: ignore[typeddict-item]
      )

  for entry_ in unclassified:
    warnings.append(
      f"Verifikat {entry_['voucher'] if entry_['voucher'] is not None else entry_['journal_entry_id']} ({entry_['entry_date']}) ändrar eget kapital med "
      + f"{_format_kr(entry_['amount'])} mot konton som inte visar vad det är för förändring. Det visas som Övriga förändringar: ange om det är en "
      + "rättelse av fel, en ändrad redovisningsprincip, en transaktion med ägarna eller något annat."
    )
  result: EquitySpecificationYear = {
    "fiscal_period_id": year.fiscal_period_id,
    "name": year.name,
    "period_start": year.period_start,
    "period_end": year.period_end,
    "posts": post_years,
    "totals": {
      "opening": sum_ore(p["opening"] for p in post_years),
      "movements": _sum_movements(post_years),  # type: ignore[typeddict-item]
      "closing": sum_ore(p["closing"] for p in post_years),
    },
    "derived": derived,
    "unclassified": unclassified,
  }
  if user_classified:
    result["user_classified"] = user_classified
  return result


type _AmountOf = Callable[[str], Decimal | None]


@dataclass
class _PresentedRow:
  post: EquityPostDefinition
  closing: Decimal
  opening: Decimal
  books_opening: Decimal
  movements: Movements


def _present_year(
  exact: EquitySpecificationYear, posts: Sequence[EquityPostDefinition], closing_of: _AmountOf, opening_of: _AmountOf | None, warnings: list[str]
) -> EquitySpecificationYear:
  """The exact (öre) year as the årsredovisning prints it, in whole kronor as the balance sheet rounds them (round_whole): a
  figure and its negative round alike, so what leaves one post in a transfer is what reaches the other. Each post closes on
  the balance sheet's own figure and opens on last year's (the comparison column), the movements rounded so the column ties.
  A rounding difference goes to the largest movement; a real gap (the books do not open on last year's close) is an 'ovrigt'
  row and a warning."""
  exact_posts = {post["concept"]: post for post in exact["posts"]}
  rows: list[_PresentedRow] = []
  for post in posts:
    exact_post = exact_posts.get(post.concept)
    closing = closing_of(post.concept)
    if closing is None:
      closing = round_whole(exact_post["closing"] if exact_post else 0)
    books_opening = round_whole(exact_post["opening"] if exact_post else 0)
    opening = opening_of(post.concept) if opening_of else None
    rounded = {kind: round_whole(moved) for kind, moved in (exact_post["movements"] if exact_post else {}).items()}
    movements: Movements = {kind: moved for kind, moved in rounded.items() if moved != 0}
    rows.append(_PresentedRow(post, closing, books_opening if opening is None else opening, books_opening, movements))

  # The year's ingående balans may already carry last year's result moved to balanserat resultat (an IB written that way,
  # or imported so): the books then open on other posts than last year's balance sheet closed on, with the same total. That
  # reallocation is the disposition the stämma decided, shown as one; a gap that changes the total is not, and is left to
  # the warning below.
  if opening_of:
    gaps = {row.post.concept: row.books_opening - row.opening for row in rows}
    if any(abs(gap) > len(posts) for gap in gaps.values()) and abs(sum(gaps.values(), _ZERO)) <= len(posts):
      kind = _internal_kind({concept: gap for concept, gap in gaps.items() if gap != 0})
      for row in rows:
        if gaps[row.post.concept] != 0:
          _add_movement(row.movements, kind, gaps[row.post.concept])

  presented: list[EquityPostYear] = []
  for row in rows:
    post, movements = row.post, row.movements
    residual = round_whole(row.closing - row.opening - sum(movements.values()))
    if residual != 0:
      if movements and abs(residual) <= len(movements) + 1:
        # Rounding to whole kronor: the largest movement takes it (the first of equals).
        _add_movement(movements, max(movements, key=lambda kind: abs(movements[kind])), residual)
      elif not opening_of and abs(residual) <= 1:
        # Rounding with nothing moving and no comparison column to tie the opening to: the opening takes it.
        row.opening = round_whole(row.opening + residual)
      else:
        _add_movement(movements, "ovrigt", residual)
        if abs(residual) > 1:
          warnings.append(
            f"{post.label} ({exact['name']}): ingående balans {_format_kr(row.opening)} och årets bokförda förändringar summerar inte till "
            + f"balansräkningens {_format_kr(row.closing)}. Skillnaden {_format_kr(residual)} visas som Övriga förändringar: kontrollera att året öppnar "
            + "på föregående års utgående balans."
          )
    if row.opening == 0 and row.closing == 0 and not movements:
      continue
    presented.append(
      {"concept": post.concept, "label": post.label, "bound": post.bound, "opening": row.opening, "movements": movements, "closing": row.closing}  # type: ignore[typeddict-item]
    )

  def whole_amounts(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**entry, "amount": round_whole(entry["amount"])} for entry in entries]

  result: EquitySpecificationYear = {
    **exact,
    "posts": presented,
    "totals": {
      "opening": sum((p["opening"] for p in presented), _ZERO),
      "movements": _sum_movements(presented),  # type: ignore[typeddict-item]
      "closing": sum((p["closing"] for p in presented), _ZERO),
    },
    "unclassified": whole_amounts(exact["unclassified"]),
  }
  if "user_classified" in exact:
    result["user_classified"] = whole_amounts(exact["user_classified"])
  return result


def _presented(balance_sheet: K2MappingResult, concept: str, field: YearField) -> Decimal | None:
  amount = balance_sheet.br.get(concept)
  return amount.of(field) if amount else None


def _exact_issues(exact: EquitySpecificationYear, posts: Sequence[EquityPostDefinition], balance_sheet: K2MappingResult, field: YearField) -> list[str]:
  """Where the books (exact, öre) and the balance sheet disagree by more than its rounding: a post by more than a krona, eget
  kapital by more than a krona per post. Any entry blocks the version (AR-EQUITY-SPECIFICATION-MISMATCH)."""
  issues: list[str] = []
  closings = {post["concept"]: post["closing"] for post in exact["posts"]}
  for post in posts:
    presented, books = _presented(balance_sheet, post.concept, field), closings.get(post.concept, _ZERO)
    if presented is not None and abs(books - presented) > 1:
      issues.append(f"{post.label} {exact['name']}: bokföringen {_format_kr(books)}, balansräkningen {_format_kr(presented)}.")
  equity, total = balance_sheet.totals.eget_kapital.of(field), exact["totals"]["closing"]
  if equity is not None and abs(total - equity) > len(posts):
    issues.append(f"Eget kapital {exact['name']}: bokföringen {_format_kr(total)}, balansräkningen {_format_kr(equity)}.")
  return issues


def build_equity_specification(
  *,
  posts: Sequence[EquityPostDefinition],
  current: EquityYearInput,
  previous: EquityYearInput | None,
  balance_sheet: K2MappingResult,
  current_year_derived: bool = False,
  overrides: EquityMovementOverrides | None = None,
  placement: Placement | None = None,
  row_labels: Literal["k2"] | None = None,
) -> EquitySpecification:
  """Both years, pure: the books' movements, presented in whole kronor against the balance sheet as the årsredovisning
  presents it. `integrity_issues` lists every disagreement between the books and the balance sheet
  (equity_specification_issues adds the presented ones); completeness blocks the version on any.

  `current_year_derived`: the balance sheet derives the current year's Årets resultat because the year is not closed yet
  (K2MappingResult.current_year_derived); the current year is then tied to it as a comparison year is."""
  warnings: list[str] = []
  overrides = overrides or {}
  has_previous_column = previous is not None and balance_sheet.totals.eget_kapital.previous is not None

  def tied(year: EquityYearInput, field: YearField) -> EquityYearInput:
    presented = {post.concept: _presented(balance_sheet, post.concept, field) for post in posts}
    return replace(year, balance_sheet_closing={concept: value for concept, value in presented.items() if value is not None})

  def br_value(field: YearField) -> _AmountOf:
    def value(concept: str) -> Decimal | None:
      presented = _presented(balance_sheet, concept, field)
      return None if presented is None else round_whole(presented)

    return value

  exact_current = compute_equity_specification_year(posts, tied(current, "current") if current_year_derived else current, overrides, warnings)
  exact_previous = compute_equity_specification_year(posts, tied(previous, "previous"), overrides, warnings) if previous else None
  integrity_issues = _exact_issues(exact_current, posts, balance_sheet, "current")
  if exact_previous and has_previous_column:
    integrity_issues += _exact_issues(exact_previous, posts, balance_sheet, "previous")
  previous_value = br_value("previous") if has_previous_column else None
  presented_previous = _present_year(exact_previous, posts, previous_value or (lambda _: None), None, warnings) if exact_previous else None
  presented_current = _present_year(exact_current, posts, br_value("current"), previous_value, warnings)
  present = {kind for year in (presented_current, presented_previous) if year for post in year["posts"] for kind in post["movements"]}
  specification: EquitySpecification = {
    "placement": placement or "management_report",
    "current": presented_current,
    "previous": presented_previous,
    "kinds": [info.kind for info in EQUITY_MOVEMENT_KINDS if info.kind in present],
    "warnings": warnings,
    "integrity_issues": integrity_issues,
  }
  if row_labels:
    specification["row_labels"] = row_labels
  return specification


def equity_specification_issues(spec: EquitySpecification, balance_sheet: K2MappingResult) -> list[str]:
  """Where the specification and the balance sheet disagree: the books against the balance sheet (integrity_issues, computed
  when it was built), then the presented figures: every post's closing against the post, the total against eget kapital, and
  each column from opening to closing. An empty list is the only acceptable answer; completeness turns any entry into the
  blocking AR-EQUITY-SPECIFICATION-MISMATCH."""
  issues = list(spec.get("integrity_issues") or [])
  years: list[tuple[EquitySpecificationYear, YearField]] = [(spec["current"], "current")]
  if spec["previous"] and balance_sheet.totals.eget_kapital.previous is not None:
    years.append((spec["previous"], "previous"))
  for year, field in years:
    for post in year["posts"]:
      presented = _presented(balance_sheet, post["concept"], field)
      if presented is not None and round_whole(presented) != post["closing"]:
        issues.append(f"{post['label']} {year['name']}: specifikationen {_format_kr(post['closing'])}, balansräkningen {_format_kr(presented)}.")
    equity, total = balance_sheet.totals.eget_kapital.of(field), year["totals"]["closing"]
    if equity is not None and round_whole(equity) != total:
      issues.append(f"Eget kapital {year['name']}: specifikationen {_format_kr(total)}, balansräkningen {_format_kr(equity)}.")
    for post in year["posts"]:
      if post["opening"] + sum(post["movements"].values()) != post["closing"]:
        issues.append(f"{post['label']} {year['name']}: ingående balans och årets förändringar summerar inte till utgående balans.")
  return issues


@dataclass(frozen=True)
class EquityTableColumn:
  concept: str
  label: str


@dataclass(frozen=True)
class EquityTableRow:
  # 'opening', 'closing' or the EquityMovementKind.
  key: str
  label: str
  # One cell per column, then the total.
  cells: list[Number]
  total: Number
  is_total: bool


@dataclass(frozen=True)
class EquityTable:
  year: str
  columns: list[EquityTableColumn]
  rows: list[EquityTableRow]


def equity_specification_table(year: Mapping[str, Any], framework: EquityFramework = "k3") -> EquityTable:
  """An EquitySpecificationYear as a table: one column per post that holds anything, rows from the opening balance
  through each kind to the closing balance. Shared by the K2 and K3 PDFs and the in-app preview so they cannot differ;
  the row labels are the regelverk's (equity_movement_label)."""
  posts, totals = year["posts"], year["totals"]
  rows = [EquityTableRow("opening", "Belopp vid årets ingång", [post["opening"] for post in posts], totals["opening"], True)]
  for info in EQUITY_MOVEMENT_KINDS:
    total = totals["movements"].get(info.kind)
    cells = [post["movements"].get(info.kind) or Decimal(0) for post in posts]
    if total is None and all(is_zero_ore(cell) for cell in cells):
      continue
    rows.append(EquityTableRow(info.kind, equity_movement_label(info.kind, framework), cells, total or Decimal(0), False))
  rows.append(EquityTableRow("closing", "Belopp vid årets utgång", [post["closing"] for post in posts], totals["closing"], True))
  return EquityTable(year["name"], [EquityTableColumn(post["concept"], post["label"]) for post in posts], rows)


@dataclass(frozen=True)
class IbUb:
  ib: Decimal
  ub: Decimal


@dataclass(frozen=True)
class EgetKapitalForandring:
  """The K2 iXBRL document's collapsed equity table (src/lib/bokslut/ixbrl/types.ts)."""

  aktiekapital: IbUb
  balanserat_resultat: IbUb
  arets_resultat: IbUb
  totalt: IbUb
  ovriga_poster: IbUb
  balanseras_i_ny_rakning: Decimal
  utdelning: Decimal
  forandring_aktiekapital: Decimal
  ovrig_forandring_balanserat: Decimal
  arets_resultat_rorelse: Decimal


def k2_equity_table_input(spec: EquitySpecification) -> EgetKapitalForandring:
  """The input of the K2 iXBRL document's collapsed equity table, from the specification instead of balance residuals. The
  document prints the specification per post where it can; this table stays for an input that cannot. It has columns for
  Aktiekapital, Balanserat resultat and Årets resultat (the rest in one untagged "Övriga poster" column) and rows for:
    - balanseras_i_ny_rakning: everything that left Årets resultat other than the year's own result (last year's result
      disposed);
    - utdelning: the dividends of the year, as a positive amount;
    - ovrig_forandring_balanserat: what else moved balanserat resultat (tillskott, omföringar, corrections), never called a
      dividend;
    - arets_resultat_rorelse: the year's result.
  IB is last year's closing as the balance sheet's comparison column shows it (the iXBRL tags both with the same balans1
  facts, which must be equal, TA 2.7.3); without a comparison year it is this year's opening from the trial balance.
  Balansering is what closes the Årets resultat column, so that column ties even when the books break balanskontinuitet
  (the specification warns about that separately)."""
  year, previous = spec["current"], spec["previous"]
  posts = {post["concept"]: post for post in year["posts"]}
  previous_posts = {post["concept"]: post for post in previous["posts"]} if previous else {}

  def ib_ub(concept: str) -> IbUb:
    now, before = posts.get(concept), previous_posts.get(concept)
    opening = (before["closing"] if before else _ZERO) if previous else now["opening"] if now else _ZERO
    return IbUb(opening, now["closing"] if now else _ZERO)

  aktiekapital, balanserat, arets_resultat = ib_ub("Aktiekapital"), ib_ub(_RETAINED), ib_ub(_RESULT)
  totalt = IbUb(previous["totals"]["closing"] if previous else year["totals"]["opening"], year["totals"]["closing"])
  result_post = posts.get(_RESULT)
  rorelse = round_ore(result_post["movements"].get("arets_resultat", 0) if result_post else 0)
  balanseras = round_ore(arets_resultat.ib - arets_resultat.ub + rorelse)
  utdelning = round_ore(-year["totals"]["movements"].get("utdelning", _ZERO))
  return EgetKapitalForandring(
    aktiekapital=aktiekapital,
    balanserat_resultat=balanserat,
    arets_resultat=arets_resultat,
    totalt=totalt,
    ovriga_poster=IbUb(
      round_ore(totalt.ib - aktiekapital.ib - balanserat.ib - arets_resultat.ib),
      round_ore(totalt.ub - aktiekapital.ub - balanserat.ub - arets_resultat.ub),
    ),
    balanseras_i_ny_rakning=balanseras,
    utdelning=utdelning,
    forandring_aktiekapital=round_ore(aktiekapital.ub - aktiekapital.ib),
    ovrig_forandring_balanserat=round_ore(balanserat.ub - balanserat.ib - balanseras + utdelning),
    arets_resultat_rorelse=rorelse,
  )


@dataclass(frozen=True)
class ReportEquityYear:
  period: ReportPeriod
  # The year's FULL trial balance (generate_trial_balance rows, opening balances included).
  tb_rows: Sequence[TrialBalanceRow]


def _equity_entry(entry: AccountLinesEntry) -> EquityEntry:
  number = entry["voucher_number"]
  return EquityEntry(
    id=str(entry["id"]),
    voucher=None if number is None else f"{entry['voucher_series'] or ''}{number}",
    entry_date=str(entry["entry_date"]),
    description=entry["description"],
    source_type=entry["source_type"],
    reverses_id=str(entry["reverses_id"]) if entry["reverses_id"] else None,
    lines=[EquityEntryLine(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in entry["lines"]],
  )


async def load_equity_entries(
  session: AsyncSession, company_id: UUID, period: ReportPeriod, opening_balance_entry_id: str | None, accounts: Sequence[str]
) -> list[EquityEntry]:
  """The year's posted (and reversed, with their storno) verifikat that touch an equity account, each with every line, the
  ingående balans verifikat left out as the trial balance leaves it out."""
  entries = await fetch_entries_with_account_lines(
    session,
    company_id,
    start=date.fromisoformat(period["period_start"]),
    end=date.fromisoformat(period["period_end"]),
    accounts=accounts,
    statuses=["posted", "reversed"],
    all_lines=True,
  )
  return [_equity_entry(entry) for entry in entries if str(entry["id"]) != opening_balance_entry_id]


async def load_equity_specification(
  session: AsyncSession,
  company_id: UUID,
  *,
  posts: Sequence[EquityPostDefinition],
  current: ReportEquityYear,
  previous: ReportEquityYear | None,
  balance_sheet: K2MappingResult,
  current_year_derived: bool = False,
  overrides: EquityMovementOverrides | None = None,
  placement: Placement | None = None,
  row_labels: Literal["k2"] | None = None,
) -> EquitySpecification:
  """The specification for an årsredovisning: reads the verifikat of the year (and of the comparison year) that touch equity
  and builds both years against the balance sheet the report presents."""
  accounts = equity_account_numbers(posts)
  years = [year for year in (current, previous) if year]
  opening_entries = await repository.opening_balance_entry_ids(session, company_id, [UUID(year.period["id"]) for year in years])

  async def year_input(year: ReportEquityYear) -> EquityYearInput:
    period = year.period
    entries = await load_equity_entries(session, company_id, period, opening_entries.get(period["id"]), accounts)
    return EquityYearInput(period["id"], period["name"], period["period_start"], period["period_end"], year.tb_rows, entries)

  return build_equity_specification(
    posts=posts,
    current=await year_input(current),
    previous=await year_input(previous) if previous else None,
    balance_sheet=balance_sheet,
    current_year_derived=current_year_derived,
    overrides=overrides,
    placement=placement,
    row_labels=row_labels,
  )
