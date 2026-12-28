"""Räntefördelning, NE R29-R31 (src/lib/bokslut/enskild-firma/rantefordelning-calculator.ts)."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal

from api.closing.enskild_firma.types import EfDeclarationItem
from api.common.format import intl_decimal
from api.money import Number, to_double, truncate_to_whole_kronor, whole_krona_percentage

RANTEFORDELNING_SLR_PCT_BY_INCOME_YEAR: Mapping[int, Decimal] = {2024: Decimal("2.62"), 2025: Decimal("1.96"), 2026: Decimal("2.55")}
"""Statslåneräntan 30 november the year before the inkomstår, in percent, keyed by inkomstår: the calendar year the
beskattningsår ends in (IL 33 kap). Raw values, because räntefördelning has its own floors below. The AB schablonintäkt table
(closing/periodiseringsfond.py) carries the same figures already floored at 0,5 %, so it cannot serve here.

Sources: swedish-ef-skatteplanering, rantefordelning-planning.md "Rates by year"; Skatteverket, Räntefördelning (7,96 % and
2,96 % for inkomstår 2025). A year missing here is never guessed: no räntefördelning is computed and the preview says why. Add
the next year when the 30 november figure is published."""

POSITIVE_RANTEFORDELNING_ADD_PCT = 6
"""Positiv räntefördelning: SLR + 6 procentenheter, the SLR never below 0."""
NEGATIVE_RANTEFORDELNING_ADD_PCT = 1
"""Negativ räntefördelning: SLR + 1 procentenhet, the SLR never below 0,5 %."""

RANTEFORDELNING_REFORM_START = "2025-01-01"
"""Beskattningsår that begin on or after this date follow prop. 2024/25:1: positive räntefördelning from a kapitalunderlag of
0 kr, negative only below -500 000 kr, and a sparat fördelningsbelopp usable whatever the kapitalunderlag. Earlier beskattningsår
keep the ±50 000 kr limits."""

NEGATIVE_THRESHOLD = -500_000
"""Negativ räntefördelning is mandatory below this kapitalunderlag (from 2025)."""
# The limits for a beskattningsår that began before 2025.
PRE_2025_POSITIVE_THRESHOLD = 50_000
PRE_2025_NEGATIVE_THRESHOLD = -50_000


@dataclass(frozen=True, slots=True)
class RantefordelningResult:
  # NE R30 and R31, whole kronor.
  r30: int = 0
  r31: int = 0
  # Positivt fördelningsbelopp som sparas till nästa beskattningsår (NE Övriga uppgifter, fältkod 8011).
  sparat_till_nasta_ar: int = 0
  # The form's footnote 4: the kapitalunderlag (8009/8010) is given by one who reported räntefördelning in R30 or R31, or whose
  # sparat fördelningsbelopp grew this year.
  kapitalunderlag_required: bool = False
  # The R30 and R31 cards.
  items: list[EfDeclarationItem] = field(default_factory=list)
  # Why no räntefördelning was computed (a rate not yet known).
  warnings: list[str] = field(default_factory=list)


def beskattningsar_months(period_start: str, period_end: str) -> int:
  """Calendar months the beskattningsår spans, its first and last month included."""
  return (int(period_end[:4]) - int(period_start[:4])) * 12 + int(period_end[5:7]) - int(period_start[5:7]) + 1


def _pct(value: Decimal) -> str:
  return intl_decimal(value, minimum_fraction_digits=2, maximum_fraction_digits=2)


def _fordelningsbelopp(base: Decimal | int, rate_pct: Decimal, months: int) -> int:
  """The rate on the kapitalunderlag, jämkat for a beskattningsår longer or shorter than twelve months (Skatteverket,
  Räntefördelning: "120 000 × 9 ÷ 12 = 90 000"), öre dropped (SFL 22 kap 1 §)."""
  return int(whole_krona_percentage(base if months == 12 else to_double(base) * months / 12, rate_pct))


def calculate_rantefordelning(
  *, kapitalunderlag: Decimal | int, result_before_rantefordelning: Number, period_start: str, period_end: str, sparat_fordelningsbelopp: Number | None = None
) -> RantefordelningResult:
  """Räntefördelning for an enskild firma (IL 33 kap; NE R29-R31).

  Positive: this year's fördelningsbelopp plus the sparat fördelningsbelopp from earlier years, at most the överskott before
  räntefördelning ("dock högst överskott vid R29" on the form). What is not used is saved to the next year. Negative: mandatory
  below the threshold, whatever the result.

  `kapitalunderlag` is the previous year's utgång as on Skatteverket's hjälpblankett SKV 2196: after every adjustment, the
  addition of sparat fördelningsbelopp included. Never added again here. The inkomstår, the limits and the jämkning follow from
  the period.

  Never produces a journal entry: räntefördelning is declaration-only."""
  sparat_in = max(0, int(truncate_to_whole_kronor(sparat_fordelningsbelopp or 0)))
  if kapitalunderlag == 0 and sparat_in == 0:
    return RantefordelningResult()

  income_year = int(period_end[:4])
  slr_pct = RANTEFORDELNING_SLR_PCT_BY_INCOME_YEAR.get(income_year)
  if slr_pct is None:
    # Between -500 000 and 0 kr with nothing saved there is no räntefördelning whatever the rate: nothing to warn about.
    if NEGATIVE_THRESHOLD <= kapitalunderlag < 0 and sparat_in == 0:
      return RantefordelningResult()
    return RantefordelningResult(
      warnings=[
        f"Räntesatsen för räntefördelning inkomstår {income_year} är inte känd ännu (statslåneräntan 30 november {income_year - 1}). "
        + "Räntefördelning beräknas inte."
      ]
    )
  months = beskattningsar_months(period_start, period_end)
  after_reform = period_start >= RANTEFORDELNING_REFORM_START
  positive_pct = max(Decimal(0), slr_pct) + POSITIVE_RANTEFORDELNING_ADD_PCT
  negative_pct = max(Decimal("0.5"), slr_pct) + NEGATIVE_RANTEFORDELNING_ADD_PCT
  negative_threshold = NEGATIVE_THRESHOLD if after_reform else PRE_2025_NEGATIVE_THRESHOLD

  positive_allowed = kapitalunderlag >= 0 if after_reform else kapitalunderlag > PRE_2025_POSITIVE_THRESHOLD
  ars_belopp = _fordelningsbelopp(kapitalunderlag, positive_pct, months) if positive_allowed else 0
  # The skill gives the pre-2025 rule for a sparat belopp only as "not against a negative kapitalunderlag": such a year leaves it
  # unused (and saved) rather than guessing.
  sparat_usable = sparat_in if after_reform else 0
  r30 = min(ars_belopp + sparat_usable, max(0, int(truncate_to_whole_kronor(result_before_rantefordelning))))
  sparat_till_nasta_ar = ars_belopp + sparat_in - r30
  negative_mandatory = kapitalunderlag < negative_threshold
  r31 = _fordelningsbelopp(-kapitalunderlag, negative_pct, months) if negative_mandatory else 0

  jamkning = "" if months == 12 else f", jämkat till {months} av 12 månader"
  items: list[EfDeclarationItem] = []

  if ars_belopp > 0 or sparat_in > 0:
    basis: list[str] = []
    if ars_belopp > 0:
      basis.append(f"{_pct(positive_pct)} % på kapitalunderlaget {intl_decimal(kapitalunderlag)} kr{jamkning} ger {intl_decimal(ars_belopp)} kr")
    if sparat_usable > 0:
      basis.append(f"sparat fördelningsbelopp {intl_decimal(sparat_usable)} kr")
    warnings: list[str] = []
    if not after_reform and sparat_in > 0:
      warnings.append(
        "Sparat fördelningsbelopp är inte använt: beskattningsåret började före 2025, då andra regler gällde. Kontrollera själv om det får användas."
      )
    if sparat_till_nasta_ar > 0:
      warnings.append(
        f"{intl_decimal(sparat_till_nasta_ar)} kr sparas till nästa år. Fyll i det under Övriga uppgifter: "
        + '"Positivt fördelningsbelopp som sparas till nästa beskattningsår".'
      )
    items.append(
      {
        "kind": "rantefordelning_positive",
        "label": "Positiv räntefördelning (frivillig)",
        "description": (f"{', plus '.join(basis)}. " if basis else "")
        + "Avdrag i NE R30, högst överskottet före räntefördelning (R29). Samma belopp tas upp som inkomst av kapital i Inkomstdeklaration 1 punkt 11.1.",
        "amount": r30,
        "ne_ruta": "R30",
        "computation": {
          "incomeYear": income_year,
          "months": months,
          "slrPct": slr_pct,
          "positiveRatePct": positive_pct,
          "kapitalunderlag": kapitalunderlag,
          "arsFordelningsbelopp": ars_belopp,
          "sparatFordelningsbelopp": sparat_in,
          "resultBeforeRantefordelning": result_before_rantefordelning,
          "r30": r30,
          "sparatTillNastaAr": sparat_till_nasta_ar,
        },
        "warnings": warnings,
      }
    )

  if negative_mandatory:
    items.append(
      {
        "kind": "rantefordelning_negative",
        "label": "Negativ räntefördelning (obligatorisk)",
        "description": f"{_pct(negative_pct)} % på kapitalunderskottet {intl_decimal(-kapitalunderlag)} kr{jamkning}. "
        + "Läggs till resultatet i NE R31; samma belopp dras av i inkomst av kapital i Inkomstdeklaration 1 punkt 11.2.",
        "amount": r31,
        "ne_ruta": "R31",
        "computation": {
          "incomeYear": income_year,
          "months": months,
          "slrPct": slr_pct,
          "negativeRatePct": negative_pct,
          "kapitalunderlag": kapitalunderlag,
          "r31": r31,
        },
        "warnings": [
          f"Negativ räntefördelning är obligatorisk när kapitalunderlaget är mer negativt än {'-500 000' if after_reform else '-50 000'} kr.",
        ],
      }
    )

  return RantefordelningResult(
    r30=r30,
    r31=r31,
    sparat_till_nasta_ar=sparat_till_nasta_ar,
    kapitalunderlag_required=r30 > 0 or r31 > 0 or sparat_till_nasta_ar > sparat_in,
    items=items,
  )
