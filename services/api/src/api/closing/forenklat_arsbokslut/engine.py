"""The förenklat årsbokslut (BFNAR 2010:1) from trial balances: the resultaträkning and balansräkning in the bilaga 2 layout with
comparatives, and the checks that decide whether the document may be made (src/lib/bokslut/forenklat-arsbokslut/engine.ts).

Pure: the caller reads the books (service.py) and this turns two trial balances per year into the statements. The
resultaträkning reads the books before the resultatavslut, the balansräkning after it, as the årsredovisning does.

Blockers (the PDF is refused):

- the year is not closed in the books;
- an account outside every post carries a balance (another form's equity);
- an avsättning is booked (BFNAR 2010:1 6.68);
- the balansräkning does not balance;
- årets över-/underskott differs from the closing account (2069).

Warnings: förutbetalda medlemsavgifter (6.73, 7.1), nettoomsättning above 3 MSEK (BFL 6 kap. 3 §), and a comparison year that is
missing, derived or unbalanced."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import NamedTuple

from api.annual_report.trial_balance import TrialBalancePair, TrialBalanceRow, net
from api.closing.forenklat_arsbokslut.account_mapping import (
  K1ExclusionReason,
  is_result_account,
  is_statement_account,
  k1_exclusion_for_account,
  k1_post_for_account,
)
from api.closing.forenklat_arsbokslut.bilaga2 import ASSET_POSTS, BALANSRAKNING_LAYOUT, RESULTATRAKNING_LAYOUT, K1LayoutRow, K1Post, Post, Rubrik, Summa
from api.closing.forenklat_arsbokslut.types import K1Amounts, K1Check, K1Computation, K1PostAccount, K1StatementRow
from api.common.format import format_currency
from api.money import equal_ore, is_zero_ore, round_ore, sum_ore

# BFL 6 kap. 3 § andra stycket: nettoomsättning normally at most three million kronor.
NETTOOMSATTNING_LIMIT = 3_000_000

# BAS 2972 Förutbetalda medlemsavgifter: not a förskott under BFNAR 2010:1 6.73.
PREPAID_MEMBER_FEES_ACCOUNT = "2972"

_NETTOOMSATTNING_POSTS: tuple[K1Post, ...] = ("medlemsavgifter", "gavorOchBidrag", "ovrigaVerksamhetsintakter", "forsaljningsintakter")

_CLOSING_ACCOUNT_NAME = "Årets resultat"

_ZERO = Decimal(0)

_LAYOUT = (*RESULTATRAKNING_LAYOUT, *BALANSRAKNING_LAYOUT)
_POSTS = frozenset(row.key for row in _LAYOUT if isinstance(row, Post))


@dataclass(frozen=True, slots=True)
class K1EngineInput:
  current: TrialBalancePair
  # The previous räkenskapsår's balances; None when there is none or it could not be read.
  previous: TrialBalancePair | None
  # Whether the räkenskapsår is closed in the books (fiscal_periods.is_closed).
  is_closed: bool
  # The form's closing account (profile equity.closing, 2069): the balansräkning's årets över-/underskott.
  closing_account: str
  # Set when a previous räkenskapsår exists but its balances could not be read.
  previous_unavailable: bool = False


class _NamedBalance(NamedTuple):
  account_number: str
  account_name: str
  # Debit minus credit.
  balance: Decimal


class _Excluded(NamedTuple):
  account: _NamedBalance
  reason: K1ExclusionReason


class _PostEntry(NamedTuple):
  name: str
  amount: Decimal


@dataclass(slots=True)
class _YearResult:
  posts: dict[str, Decimal] = field(default_factory=lambda: dict.fromkeys(_POSTS, _ZERO))
  accounts: dict[str, dict[str, _PostEntry]] = field(default_factory=dict)
  excluded: list[_Excluded] = field(default_factory=list)
  # Årets över-/underskott by the resultaträkning (credit positive).
  resultat_result: Decimal = _ZERO
  # Saldo on the closing account (credit positive).
  closing_balance: Decimal = _ZERO
  # What is still on the result accounts in the full trial balance (credit positive); zero once closed.
  unclosed_result: Decimal = _ZERO
  # The balansräkning's årets över-/underskott was taken from the result accounts, not the closing account.
  derived: bool = False
  prepaid_member_fees: Decimal = _ZERO

  def add(self, post: str, number: str, name: str, amount: Decimal) -> None:
    self.posts[post] = round_ore(self.posts[post] + amount)
    entries = self.accounts.setdefault(post, {})
    held = entries[number].amount if number in entries else _ZERO
    entries[number] = _PostEntry(name, round_ore(held + amount))


def _balances(rows: Sequence[TrialBalanceRow]) -> list[_NamedBalance]:
  return [_NamedBalance(row["account_number"], row["account_name"], round_ore(net(row, "closing"))) for row in rows]


def _read_resultatrakning(year: _YearResult, rows: Sequence[TrialBalanceRow]) -> None:
  """The result accounts before the resultatavslut. An income is credit (positive), a cost debit (negative)."""
  for number, name, balance in _balances(rows):
    if not is_result_account(number) or is_zero_ore(balance):
      continue
    post = k1_post_for_account(number, balance)
    # 899x has none: årets resultat is the sum of the posts, never a post.
    if post:
      year.add(post, number, name, -balance)
  year.resultat_result = sum_ore(year.posts[row.key] for row in RESULTATRAKNING_LAYOUT if isinstance(row, Post))


def _read_balansrakning(year: _YearResult, rows: Sequence[TrialBalanceRow], closing_account: str) -> None:
  """Classes 1-2 after the resultatavslut. Assets debit minus credit; eget kapital, reserver and skulder credit minus debit."""
  for account in _balances(rows):
    number, name, balance = account
    if not is_statement_account(number) or is_zero_ore(balance):
      continue
    if is_result_account(number):
      year.unclosed_result = round_ore(year.unclosed_result - balance)
      continue
    if number == closing_account:
      year.closing_balance = round_ore(year.closing_balance - balance)
      continue
    if number == PREPAID_MEMBER_FEES_ACCOUNT:
      year.prepaid_member_fees = round_ore(year.prepaid_member_fees - balance)
    reason = k1_exclusion_for_account(number)
    if reason:
      year.excluded.append(_Excluded(account, reason))
      continue
    post = k1_post_for_account(number, balance)
    if post:
      year.add(post, number, name, balance if post in ASSET_POSTS else -balance)


def _place_the_result(year: _YearResult, closing_account: str) -> None:
  """Årets över-/underskott. Once the year is closed, the result sits on the closing account. A year never closed in these books
  (a comparison year done in another system, or the current year before the wizard ran) still carries it on the result accounts:
  that is the year's result, and what is on the closing account was carried in from earlier years."""
  if is_zero_ore(year.unclosed_result):
    year.posts["aretsOverUnderskott"] = year.closing_balance
    if not is_zero_ore(year.closing_balance):
      year.accounts["aretsOverUnderskott"] = {closing_account: _PostEntry(_CLOSING_ACCOUNT_NAME, year.closing_balance)}
    return
  year.derived = True
  year.posts["aretsOverUnderskott"] = year.unclosed_result
  if not is_zero_ore(year.closing_balance):
    year.add("balanseradeOverUnderskott", closing_account, _CLOSING_ACCOUNT_NAME, year.closing_balance)


def _move_a_net_skattefordran(year: _YearResult) -> None:
  """A net skattefordran is not a skatteskuld: BFN example 5-1 step 10 puts it under Övriga fordringar."""
  if year.posts["skatteskulder"] >= 0:
    return
  year.posts["ovrigaFordringar"] = round_ore(year.posts["ovrigaFordringar"] - year.posts["skatteskulder"])
  year.posts["skatteskulder"] = _ZERO
  target = year.accounts.setdefault("ovrigaFordringar", {})
  for number, entry in year.accounts.pop("skatteskulder").items():
    held = target[number].amount if number in target else _ZERO
    target[number] = _PostEntry(entry.name, round_ore(held - entry.amount))


def _compute_year(balances: TrialBalancePair, closing_account: str) -> _YearResult:
  year = _YearResult()
  _read_resultatrakning(year, balances.pre_closing)
  _read_balansrakning(year, balances.full, closing_account)
  _place_the_result(year, closing_account)
  _move_a_net_skattefordran(year)
  return year


def _summa_values(posts: dict[str, Decimal]) -> dict[str, Decimal]:
  values: dict[str, Decimal] = {}
  for row in _LAYOUT:
    if isinstance(row, Summa):
      values[row.key] = sum_ore(values[term] if term in values else posts[term] for term in row.terms)
  return values


def _shown_rows(layout: Sequence[K1LayoutRow], years: Sequence[_YearResult]) -> set[str]:
  """The posts and summeringsrader that are printed. A summeringsrad that adds posts is printed when one of them is; one that
  only repeats the line above it (no post of its own printed) is left out, as BFN's example 5-2 does."""
  shown: set[str] = {row.key for row in layout if isinstance(row, Post) and any(not is_zero_ore(year.posts[row.key]) for year in years)}
  for row in layout:
    if isinstance(row, Summa):
      terms = [term for term in row.terms if term in _POSTS] or row.terms
      if row.always or any(term in shown for term in terms):
        shown.add(row.key)
  return shown


def _build_rows(layout: Sequence[K1LayoutRow], current: _YearResult, previous: _YearResult | None) -> list[K1StatementRow]:
  current_sums = _summa_values(current.posts)
  previous_sums = _summa_values(previous.posts) if previous else None
  shown = _shown_rows(layout, [current, previous] if previous else [current])

  rows: list[K1StatementRow] = []
  for index, row in enumerate(layout):
    if isinstance(row, Rubrik):
      # Printed when a post under it is: the posts up to the next rubrik or summeringsrad.
      for below in layout[index + 1 :]:
        if not isinstance(below, Post):
          break
        if below.key in shown:
          rows.append({"kind": "rubrik", "key": row.key, "label": row.label, "current": None, "previous": None})
          break
    elif row.key not in shown:
      continue
    elif isinstance(row, Post):
      rows.append(
        {
          "kind": "post",
          "key": row.key,
          "label": row.label,
          "current": current.posts[row.key],
          "previous": previous.posts[row.key] if previous else None,
          "accounts": _accounts_of(row.key, current, previous),
        }
      )
    else:
      rows.append(
        {
          "kind": "summa",
          "key": row.key,
          "label": row.label,
          "current": current_sums[row.key],
          "previous": previous_sums[row.key] if previous_sums else None,
        }
      )
  return rows


def _accounts_of(post: str, current: _YearResult, previous: _YearResult | None) -> list[K1PostAccount]:
  now = current.accounts.get(post, {})
  before = previous.accounts.get(post, {}) if previous else {}
  return [
    {
      "account_number": number,
      "account_name": (now.get(number) or before[number]).name,
      "current": now[number].amount if number in now else _ZERO,
      "previous": (before[number].amount if number in before else _ZERO) if previous else None,
    }
    for number in sorted({*now, *before})
  ]


def _kr(amount: Decimal) -> str:
  """ "1 234,56 kr": an amount as a bookkeeper reads it in a message."""
  return format_currency(amount, "SEK", minimum_fraction_digits=2)


def _name_accounts(accounts: Sequence[_NamedBalance]) -> str:
  return ", ".join(f"{a.account_number} {a.account_name} ({_kr(abs(a.balance))} {'kredit' if a.balance < 0 else 'debet'})" for a in accounts)


def _nettoomsattning(posts: dict[str, Decimal]) -> Decimal:
  return sum_ore(posts[post] for post in _NETTOOMSATTNING_POSTS)


def _blockers(given: K1EngineInput, current: _YearResult, sums: dict[str, Decimal]) -> list[K1Check]:
  blockers: list[K1Check] = []
  if not given.is_closed:
    blockers.append(
      {
        "code": "YEAR_NOT_CLOSED",
        "message": "Räkenskapsåret är inte stängt. Gör bokslutet i bokslutsguiden först: det förenklade årsbokslutet upprättas av "
        + "den avslutade bokföringen.",
      }
    )

  avsattningar = [account for account, reason in current.excluded if reason == "avsattning"]
  if avsattningar:
    one = len(avsattningar) == 1
    blockers.append(
      {
        "code": "AVSATTNING_BOOKED",
        "message": f"{'Konto' if one else 'Kontona'} {_name_accounts(avsattningar)} är {'en avsättning' if one else 'avsättningar'}. "
        + "En förening som upprättar förenklat årsbokslut får inte göra avsättningar (BFNAR 2010:1 punkt 6.68): boka om beloppet "
        + "innan årsbokslutet upprättas.",
      }
    )

  outside = [account for account, reason in current.excluded if reason == "other_form_equity"]
  if outside:
    blockers.append(
      {
        "code": "ACCOUNT_OUTSIDE_LAYOUT",
        "message": f"{'Konto' if len(outside) == 1 else 'Kontona'} {_name_accounts(outside)} hör till eget kapital i en annan "
        + "företagsform och har ingen post i en ideell förenings förenklade årsbokslut. Boka om saldot till föreningens egna "
        + "kapital (2060-2079).",
      }
    )

  assets, claims = sums["summaTillgangar"], sums["summaEgetKapitalOchSkulder"]
  if not equal_ore(assets, claims):
    blockers.append(
      {
        "code": "BALANCE_SHEET_UNBALANCED",
        "message": f"Balansräkningen balanserar inte: summa tillgångar är {_kr(assets)} men summa eget kapital och skulder är {_kr(claims)}.",
      }
    )

  if given.is_closed and (current.derived or not equal_ore(current.resultat_result, current.closing_balance)):
    cause = (
      f"Resultatkontona har saldon kvar efter bokslutet ({_kr(current.unclosed_result)}). "
      if current.derived
      else "Kontrollera att föregående års resultat har förts om från kontot vid årets ingång. "
    )
    blockers.append(
      {
        "code": "RESULT_DIFFERS_FROM_CLOSING_ACCOUNT",
        "message": f"Årets över-/underskott enligt resultaträkningen är {_kr(current.resultat_result)} men saldot på konto "
        + f"{given.closing_account} Årets resultat är {_kr(current.closing_balance)}. {cause}Rätta bokföringen innan årsbokslutet upprättas.",
      }
    )
  return blockers


def _warnings(given: K1EngineInput, current: _YearResult, previous: _YearResult | None, previous_sums: dict[str, Decimal] | None) -> list[K1Check]:
  warnings: list[K1Check] = []
  if not is_zero_ore(current.prepaid_member_fees):
    warnings.append(
      {
        "code": "PREPAID_MEMBER_FEES",
        "message": f"Konto {PREPAID_MEMBER_FEES_ACCOUNT} Förutbetalda medlemsavgifter har ett saldo på {_kr(current.prepaid_member_fees)}. "
        + "En medlemsavgift är intäkt när den betalas och är aldrig ett förskott (BFNAR 2010:1 punkterna 6.73 och 7.1). "
        + "Kontrollera om beloppet ska redovisas som intäkt.",
      }
    )

  omsattning = _nettoomsattning(current.posts)
  if omsattning > NETTOOMSATTNING_LIMIT:
    before = _nettoomsattning(previous.posts) if previous else _ZERO
    both_years = before > NETTOOMSATTNING_LIMIT
    warnings.append(
      {
        "code": "NETTOOMSATTNING_ABOVE_LIMIT",
        "message": f"Nettoomsättningen med medlemsavgifter, gåvor och bidrag är {_kr(omsattning)}, över tre miljoner kronor"
        + (f" även föregående år ({_kr(before)})" if both_years else "")
        + ". Förenklat årsbokslut får upprättas när nettoomsättningen normalt är högst tre miljoner kronor (BFL 6 kap. 3 §); "
        + (
          "två år i rad över gränsen talar för att föreningen ska upprätta ett årsbokslut enligt BFL 6 kap. 4 §."
          if both_years
          else "ett enstaka år över gränsen kan gå, men inte flera år i rad."
        ),
      }
    )

  if given.previous_unavailable:
    warnings.append(
      {
        "code": "COMPARATIVE_YEAR_UNAVAILABLE",
        "message": "Föregående räkenskapsårs saldon kunde inte läsas, så jämförelsetal saknas. Jämförelsetal ska lämnas för varje post "
        + "och summeringsrad (BFNAR 2010:1 punkt 5.2): kontrollera föregående års bokföring.",
      }
    )
  if previous and previous.derived:
    warnings.append(
      {
        "code": "COMPARATIVE_YEAR_DERIVED",
        "message": "Föregående räkenskapsår är inte avslutat i bokföringen: årets över-/underskott i jämförelsekolumnen är hämtat från "
        + "resultatkontona. Stäm av jämförelsetalen mot föregående års fastställda årsbokslut.",
      }
    )
  if previous_sums and not equal_ore(previous_sums["summaTillgangar"], previous_sums["summaEgetKapitalOchSkulder"]):
    warnings.append(
      {
        "code": "COMPARATIVE_YEAR_UNBALANCED",
        "message": f"Jämförelsetalen i balansräkningen balanserar inte: summa tillgångar {_kr(previous_sums['summaTillgangar'])}, "
        + f"summa eget kapital och skulder {_kr(previous_sums['summaEgetKapitalOchSkulder'])}. Kontrollera föregående års bokföring.",
      }
    )
  return warnings


def compute_forenklat_arsbokslut(given: K1EngineInput) -> K1Computation:
  current = _compute_year(given.current, given.closing_account)
  previous = _compute_year(given.previous, given.closing_account) if given.previous else None
  sums = _summa_values(current.posts)
  previous_sums = _summa_values(previous.posts) if previous else None

  def total(key: str) -> K1Amounts:
    return {"current": sums[key], "previous": previous_sums[key] if previous_sums else None}

  return {
    "resultatrakning": _build_rows(RESULTATRAKNING_LAYOUT, current, previous),
    "balansrakning": _build_rows(BALANSRAKNING_LAYOUT, current, previous),
    "totals": {
      "aretsOverUnderskott": total("aretsOverUnderskottResultat"),
      "summaTillgangar": total("summaTillgangar"),
      "summaEgetKapitalOchSkulder": total("summaEgetKapitalOchSkulder"),
      "nettoomsattning": {"current": _nettoomsattning(current.posts), "previous": _nettoomsattning(previous.posts) if previous else None},
    },
    "blockers": _blockers(given, current, sums),
    "warnings": _warnings(given, current, previous, previous_sums),
  }
