"""The K3 balance sheet: K3's own posts, laid over the K2 risbs mapping (src/lib/bokslut/arsredovisning/k3-presentation.ts).

The K2 mapper (ixbrl/k2_mapper.py) folds several balances into the nearest K2 post. K3 requires them as posts of their own:
  - uppskjuten skattefordran (BAS 1370), aktuell skattefordran (1640 and an overpaid 25xx) and uppskjuten skatteskuld
    (2240) "som egna poster" (K3 4.3 kommentar, 29.6, 29.20);
  - balanserade utgifter för utvecklingsarbeten och liknande arbeten (1010-1019), fond för utvecklingsutgifter (2089) and
    fond för verkligt värde (2096), posts of ÅRL bilaga 1 that K2 does not use;
  - övriga avsättningar för skatter (2250), the rest of "Avsättningar för skatter" (ÅRL bilaga 1, C 2).

Each new post is carved out of the K2 post that held it: its amount (whole kronor, from the trial balance) moves from the
K2 concept to its own, so every subtotal and the balance sheet total stay exactly the mapper's. The K2 mapping itself is
never changed, so the K2 document and the K2 iXBRL are unaffected: only a K3 report runs through here.

Concept keys are the K3 taxonomy names (se-gen-base 2021-10-31: K3 risbs), so the K3 iXBRL tags them as they stand,
including the taxonomy's own spelling AktuellSkattefodran.
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import Decimal

from api.annual_report.equity_specification import EquityPostDefinition, k2_equity_posts
from api.annual_report.ixbrl.k2_mapper import ConceptAmount, ConceptAmounts, K2LegalForm, K2MappingResult, YearField, k2_br_post_for_account
from api.annual_report.trial_balance import TrialBalanceRow, net
from api.money import js_math_round, round_ore, sum_ore, to_double
from api.reports.income_definitions import AccountRange
from api.reports.sign_reclassification import SIGN_RECLASSIFICATION_RULES, is_in_ranges, select_reclassified_accounts

_ZERO = Decimal(0)


@dataclass(frozen=True)
class K3Split:
  """One K3 post carved out of a K2 post."""

  concept: str
  # The K2 concept the balance sits in today.
  source: str
  # 1 for a debit post, -1 for a credit post.
  sign: int
  ranges: tuple[AccountRange, ...]


def _split(concept: str, source: str, sign: int, start: str, end: str) -> K3Split:
  return K3Split(concept, source, sign, (AccountRange(start, end),))


# The K3 posts that come straight from BAS ranges, in balance sheet order.
K3_SPLITS: tuple[K3Split, ...] = (
  _split("BalanseradeUtgifterUtvecklingsarbetenLiknandeArbeten", "KoncessionerPatentLicenserVarumarkenLiknandeRattigheter", 1, "1010", "1019"),
  _split("UppskjutenSkattefordran", "AndraLangfristigaFordringar", 1, "1370", "1379"),
  _split("FondUtvecklingsutgifter", "Reservfond", -1, "2089", "2089"),
  _split("FondVerkligtVarde", "BalanseratResultat", -1, "2096", "2096"),
  _split("UppskjutenSkatteskuld", "OvrigaAvsattningar", -1, "2240", "2249"),
  _split("AvsattningarOvrigSkatt", "OvrigaAvsattningar", -1, "2250", "2259"),
)

# Aktuell skattefordran: BAS 1640-1649 with a debit balance.
_CURRENT_TAX_RECEIVABLE_RANGES = (AccountRange("1640", "1649"),)
CURRENT_TAX_RECEIVABLE_CONCEPT = "AktuellSkattefodran"
_OTHER_RECEIVABLES = "OvrigaFordringarKortfristiga"
_TAX_LIABILITY_RULE = next(rule for rule in SIGN_RECLASSIFICATION_RULES if rule.id == "tax_liability_debit_to_receivable")


def k3_br_post_for_account(account: str, legal_form: K2LegalForm) -> str | None:
  """The K3 balance sheet post of a BAS account: the post K3 carves out for it (K3_SPLITS), else the K2 post that holds
  it. None when no post covers it."""
  carved = next((split.concept for split in K3_SPLITS if is_in_ranges(account, split.ranges)), None)
  return carved or k2_br_post_for_account(account, legal_form)


def _net(row: TrialBalanceRow) -> Decimal:
  return round_ore(net(row, "closing"))


def _whole(amount: Decimal) -> Decimal:
  """Whole kronor, a half toward plus infinity (Math.round)."""
  return Decimal(int(js_math_round(to_double(round_ore(amount)))))


def _split_amount(rows: Sequence[TrialBalanceRow], split: K3Split) -> Decimal:
  return _whole(split.sign * sum_ore(_net(row) for row in rows if is_in_ranges(row["account_number"], split.ranges)))


def _current_tax_receivable(rows: Sequence[TrialBalanceRow]) -> Decimal:
  """The current tax receivable: 1640-1649 accounts in debit, plus the 25xx skatteskulder when they net to a debit (the
  mapper moves that net to Övriga fordringar: api.reports.sign_reclassification, tax_liability_debit_to_receivable)."""
  receivables = sum_ore(n for row in rows if is_in_ranges(row["account_number"], _CURRENT_TAX_RECEIVABLE_RANGES) and (n := _net(row)) > 0)
  moved = set(select_reclassified_accounts(_TAX_LIABILITY_RULE, {row["account_number"]: _net(row) for row in rows}))
  return _whole(receivables + sum_ore(_net(row) for row in rows if row["account_number"] in moved))


def _move(br: ConceptAmounts, source: str, target: str, year: YearField, amount: Decimal) -> None:
  for concept, delta in ((source, -amount), (target, amount)):
    existing = br.get(concept) or ConceptAmount(_ZERO)
    br[concept] = existing.with_year(year, (existing.of(year) or _ZERO) + delta)


def to_k3_presentation(mapping: K2MappingResult, current: Sequence[TrialBalanceRow], previous: Sequence[TrialBalanceRow] | None) -> K2MappingResult:
  """The K2 mapping with K3's own posts. `current` and `previous` are the FULL trial balances the BR was mapped from
  (previous None without a comparison year). Totals are unchanged by construction; a split that cannot come out of its K2
  post (the post holds less than the split, which only a sign reclassification could cause) is left in place."""
  has_previous = mapping.totals.tillgangar.previous is not None
  empty = ConceptAmount(_ZERO, _ZERO if has_previous else None)
  br = {**mapping.br, **dict.fromkeys((*(split.concept for split in K3_SPLITS), CURRENT_TAX_RECEIVABLE_CONCEPT), empty)}
  years: list[tuple[YearField, Sequence[TrialBalanceRow]]] = [("current", current)]
  if previous is not None and has_previous:
    years.append(("previous", previous))

  def available(concept: str, year: YearField) -> Decimal:
    held = br.get(concept)
    return (held.of(year) if held else None) or _ZERO

  for year, rows in years:
    for split in K3_SPLITS:
      amount, held = _split_amount(rows, split), available(split.source, year)
      # Only what the K2 post actually holds moves (same sign, not more).
      if amount != 0 and amount * held > 0 and abs(amount) <= abs(held):
        _move(br, split.source, split.concept, year, amount)
    tax = _current_tax_receivable(rows)
    if tax > 0 and available(_OTHER_RECEIVABLES, year) >= tax:
      _move(br, _OTHER_RECEIVABLES, CURRENT_TAX_RECEIVABLE_CONCEPT, year, tax)
  # The K2 nudge to review 2089 under Reservfond does not apply: K3 shows it as its own post.
  warnings = [warning for warning in mapping.warnings if not warning.startswith("Fond för utvecklingsutgifter (2089)")]
  return replace(mapping, br=br, warnings=warnings, presentation="k3")


def _without_account(post: EquityPostDefinition, account: str) -> EquityPostDefinition:
  ranges: list[AccountRange] = []
  for start, end in post.ranges:
    if not start <= account <= end:
      ranges.append(AccountRange(start, end))
      continue
    if start < account:
      ranges.append(AccountRange(start, str(int(account) - 1)))
    if account < end:
      ranges.append(AccountRange(str(int(account) + 1), end))
  return replace(post, ranges=tuple(ranges))


def k3_equity_posts(legal_form: K2LegalForm) -> list[EquityPostDefinition]:
  """The equity posts of the K3 balance sheet: the K2 posts with fond för utvecklingsutgifter (2089, bound) and fond för
  verkligt värde (2096, free) as posts of their own, in ÅRL bilaga 1 order. The equity specification runs on this list for
  a K3 report, so its closing per post ties to to_k3_presentation's balance sheet."""
  posts: list[EquityPostDefinition] = []
  for post in k2_equity_posts(legal_form):
    if post.concept == "Reservfond":
      posts += [
        _without_account(post, "2089"),
        EquityPostDefinition("FondUtvecklingsutgifter", "Fond för utvecklingsutgifter", True, (AccountRange("2089", "2089"),)),
      ]
    elif post.concept == "BalanseratResultat":
      posts += [
        EquityPostDefinition("FondVerkligtVarde", "Fond för verkligt värde", False, (AccountRange("2096", "2096"),)),
        _without_account(post, "2096"),
      ]
    else:
      posts.append(post)
  return posts
