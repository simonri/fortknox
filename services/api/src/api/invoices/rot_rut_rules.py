"""src/lib/invoices/rot-rut-rules.ts (ported early by invoicing.api.01): skattereduktion (ROT, RUT, grön teknik)
rules for sales invoices: rates, work types, the per-line deduction, claim completeness and the yearly-ceiling
warnings. The deduction math runs on the doubles the TS used (`Math.round(x * 100) / 100` as js_math_round).

The owner values other modules imported before this port (DEDUCTION_TYPES, DEDUCTION_TYPE_LABELS,
DEDUCTION_LINE_ERRORS, ARTICLE_HOUSEWORK_TYPE_VALUES ...) stay spelled once, in api.invoices.service (ruling 1).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from api.bookkeeping.gross_split import net_vat
from api.common.format import intl_decimal
from api.invoices.line_amounts import compute_line_net
from api.invoices.service import (
  ARTICLE_HOUSEWORK_TYPE_VALUES,
  DEDUCTION_LINE_ERRORS,
  DEDUCTION_TYPE_LABELS,
  DEDUCTION_TYPES,
  HUS_DEDUCTION_TYPES,
  DeductionLineIssue,
)
from api.money import js_math_round, round_ore_double, to_double, truncate_to_whole_kronor

__all__ = ["ARTICLE_HOUSEWORK_TYPE_VALUES", "DEDUCTION_LINE_ERRORS", "DEDUCTION_TYPE_LABELS", "DEDUCTION_TYPES", "HUS_DEDUCTION_TYPES"]

ROT_PERCENT = 0.30
RUT_PERCENT = 0.50
ROT_MAX = 50000
RUT_MAX = 75000
COMBINED_MAX = 75000
GRON_TEKNIK_MAX = 50000


def _r2(x: float) -> float:
  return js_math_round(x * 100) / 100


def _num(value: Any) -> float:
  return to_double(value) if value is not None else 0.0


def is_deduction_type(value: Any) -> bool:
  return isinstance(value, str) and value in DEDUCTION_TYPES


def deduction_kinds_of(items: Sequence[Mapping[str, Any]]) -> list[str]:
  present = {item.get("deduction_type") for item in items if is_deduction_type(item.get("deduction_type"))}
  return [kind for kind in DEDUCTION_TYPES if kind in present]


def deduction_sek_converter(money: Mapping[str, Any] | None = None) -> Any:
  """Invoice currency -> SEK per amount (`Math.round(amount * rate * 100) / 100`), or None for a foreign currency with
  no usable booking rate."""
  currency = ((money or {}).get("currency") or "SEK").upper()
  if currency == "SEK":
    return lambda amount: amount
  rate = (money or {}).get("exchangeRate")
  if not isinstance(rate, (int, float)) or isinstance(rate, bool) or rate != rate or rate in (float("inf"), float("-inf")) or rate <= 0:
    return None
  return lambda amount: _r2(amount * rate)


def deduction_to_sek(amount: float, money: Mapping[str, Any] | None = None) -> float | None:
  to_sek = deduction_sek_converter(money)
  return to_sek(amount) if to_sek else None


ROT_WORK_TYPES = (
  {"code": "BYGG", "label": "Byggnadsarbete"},
  {"code": "EL", "label": "Elarbete"},
  {"code": "GLAS_PLAT", "label": "Glas- och plåtarbete"},
  {"code": "MARK_DRAN", "label": "Mark- och dräneringsarbete"},
  {"code": "MURNING", "label": "Murnings- och putsarbete"},
  {"code": "MALNING", "label": "Mål- och tapetseringsarbete"},
  {"code": "VVS", "label": "VVS-arbete"},
)
RUT_WORK_TYPES = (
  {"code": "STAD", "label": "Städning"},
  {"code": "KLAD", "label": "Kläd- och textilvård"},
  {"code": "SNOSKOTTNING", "label": "Snöskottning"},
  {"code": "TRADGARD", "label": "Trädgårdsarbete"},
  {"code": "BARNPASS", "label": "Barnpassning"},
  {"code": "PERSONLIG_OMS", "label": "Personlig omsorg"},
  {"code": "FLYTT", "label": "Flyttjänster"},
  {"code": "IT", "label": "IT-tjänster i hemmet"},
  {"code": "REPARATION", "label": "Reparation av vitvaror"},
  {"code": "MOBLERING", "label": "Möblering"},
  {"code": "TILLSYN", "label": "Tillsyn av bostad"},
  {"code": "TRANSPORT", "label": "Transport till försäljning (schablon)"},
  {"code": "TVATT", "label": "Tvätt vid tvättinrättning (schablon)"},
)
GRON_TEKNIK_WORK_TYPES = (
  {"code": "INSTALLATION_SOLCELLER", "label": "Installation av solceller", "percent": 0.15},
  {"code": "INSTALLATION_LAGRING", "label": "Installation av system för lagring av egenproducerad elenergi", "percent": 0.50},
  {"code": "INSTALLATION_LADDPUNKT", "label": "Installation av laddningspunkt till elfordon", "percent": 0.50},
)


def _trimmed(value: Any) -> str:
  from api.common.zod import js_trim

  return js_trim(value) if isinstance(value, str) else ""


def gron_teknik_work_type(code: str | None) -> dict[str, Any] | None:
  trimmed = _trimmed(code)
  if not trimmed:
    return None
  return next((w for w in GRON_TEKNIK_WORK_TYPES if w["code"] == trimmed), None)


def deduction_percent(kind: str | None, work_type: str | None) -> float | None:
  if not kind:
    return None
  if kind == "rot":
    return ROT_PERCENT
  if kind == "rut":
    return RUT_PERCENT
  if kind == "gron_teknik":
    found = gron_teknik_work_type(work_type)
    return found["percent"] if found else None
  return None


def deduction_type_for_work_type(code: str | None) -> str | None:
  if not code:
    return None
  if any(w["code"] == code for w in ROT_WORK_TYPES):
    return "rot"
  if any(w["code"] == code for w in RUT_WORK_TYPES):
    return "rut"
  if any(w["code"] == code for w in GRON_TEKNIK_WORK_TYPES):
    return "gron_teknik"
  return None


def work_type_label(code: str | None) -> str | None:
  trimmed = _trimmed(code)
  if not trimmed:
    return None
  hit = next((w for w in (*ROT_WORK_TYPES, *RUT_WORK_TYPES, *GRON_TEKNIK_WORK_TYPES) if w["code"] == trimmed), None)
  return hit["label"] if hit else None


def parse_article_housework_type(value: str | None) -> dict[str, str | None]:
  raw = _trimmed(value).upper()
  if not raw:
    return {"deductionType": None, "workType": None}
  kind = deduction_type_for_work_type(raw)
  if kind:
    return {"deductionType": kind, "workType": raw}
  if raw in ("ROT", "RUT"):
    return {"deductionType": raw.lower(), "workType": None}
  return {"deductionType": None, "workType": None}


def article_deduction_prefill(article: Mapping[str, Any]) -> dict[str, str | None]:
  parsed = parse_article_housework_type(article.get("housework_type"))
  if article.get("type") == "vara" and parsed["deductionType"] != "gron_teknik":
    return {"deductionType": None, "workType": None}
  return parsed


def normalize_housework_type(value: str | None) -> str | None:
  parsed = parse_article_housework_type(value)
  if parsed["workType"]:
    return parsed["workType"]
  if parsed["deductionType"]:
    return parsed["deductionType"].upper()
  return None


HOUSEWORK_TYPE_VALUES: tuple[str, ...] = ("ROT", "RUT", *(w["code"] for w in ROT_WORK_TYPES), *(w["code"] for w in RUT_WORK_TYPES))


def compute_deduction(item: Mapping[str, Any]) -> float:
  """One item's deduction in invoice currency: the kind's (grön teknik: the installation type's) percent of the net
  line total INCLUDING VAT, capped at it, öre-rounded; 0 without a deduction or a rate."""
  if not item.get("deduction_type"):
    return 0
  percent = deduction_percent(item["deduction_type"], item.get("work_type"))
  if percent is None:
    return 0
  line_total = compute_line_net(item.get("quantity"), item.get("unit_price"), item.get("discount_percent"))
  if line_total <= 0:
    return 0
  rate = _num(item.get("vat_rate"))
  line_vat = _r2(line_total * rate / 100) if rate > 0 else 0
  incl_vat = line_total + line_vat
  capped = min(incl_vat * percent, incl_vat)
  return _r2(capped)


def gron_teknik_claim_ceiling(percent: float, price_incl_vat: float) -> float:
  """gronTeknikClaimCeiling: the most a grön teknik begäran may ask for one installation type, the type's rate of its
  price incl. moms with the öre dropped from the price and from the result (SFS 2020:1066 5 §)."""
  return to_double(truncate_to_whole_kronor(percent * to_double(truncate_to_whole_kronor(price_incl_vat))))


def _line_incl_vat(item: Mapping[str, Any]) -> tuple[float, float]:
  """The line's net after its discount and the invoice_items.vat_amount the write path stores for it (lineVatAmount)."""
  net = to_double(compute_line_net(item.get("quantity"), item.get("unit_price"), item.get("discount_percent")))
  rate = _num(item.get("vat_rate"))
  return net, net_vat(net, rate / 100) if rate > 0 else 0.0


def _line_deduction(item: Mapping[str, Any]) -> float:
  """computeDeduction at f55bc8614: the share taken in whole öre times basis points, so a half öre reaches roundOre as a
  real tie. compute_deduction above keeps the old pin's arithmetic until invoicing.delta.07 merges the two."""
  percent = deduction_percent(item["deduction_type"], item.get("work_type")) if item.get("deduction_type") else None
  if percent is None:
    return 0.0
  net, vat = _line_incl_vat(item)
  if net <= 0:
    return 0.0
  incl_vat = round_ore_double(net + vat)
  share = js_math_round(incl_vat * 100) * js_math_round(percent * 10_000) / 1_000_000
  return round_ore_double(min(share, incl_vat))


def compute_line_deductions(items: Sequence[Mapping[str, Any]], currency: str | None) -> list[float]:
  """computeLineDeductions (f55bc8614, ported early by bookkeeping.delta.21; invoicing.delta.07 owns it): the deduction
  each line carries, aligned with `items`.

  SEK: every claim is rounded DOWN to whole kronor, the amount Skatteverket is asked for and pays: one claim per ROT or
  RUT invoice, one per grön teknik installation type, the latter capped at the type's rate of its whole-krona cost. The
  öre come off the claim's largest lines, so the lines still add up to it. Other currencies keep the per-line öre
  amounts: their claim converts each line to SEK first and is rounded at the payout."""
  amounts = [_line_deduction(item) for item in items]
  if (currency if currency is not None else "SEK") != "SEK":
    return amounts

  claims: dict[tuple[str, str], list[int]] = {}
  for index, item in enumerate(items):
    kind = item.get("deduction_type")
    if kind:
      claims.setdefault((kind, _trimmed(item.get("work_type")) if kind == "gron_teknik" else ""), []).append(index)

  for (kind, _), indexes in claims.items():
    total = 0.0
    for i in indexes:
      total = total + amounts[i]
    claimed = round_ore_double(total)
    claim = to_double(truncate_to_whole_kronor(claimed))
    if kind == "gron_teknik":
      percent = deduction_percent(kind, items[indexes[0]].get("work_type"))
      if percent is not None:
        cost = 0.0
        for i in indexes:
          net, vat = _line_incl_vat(items[i])
          cost = cost + net + vat
        claim = min(claim, gron_teknik_claim_ceiling(percent, cost))
    excess = round_ore_double(claimed - claim)
    # Largest lines first, ties in line order, so the split is deterministic.
    for i in sorted(indexes, key=lambda i: (-amounts[i], i)):
      if excess <= 0:
        break
      take = min(amounts[i], excess)
      amounts[i] = round_ore_double(amounts[i] - take)
      excess = round_ore_double(excess - take)
  return amounts


def compute_invoice_deduction_total(items: Sequence[Mapping[str, Any]]) -> float:
  total = 0.0
  for item in items:
    total += compute_deduction(item)
  return _r2(total)


def compute_deduction_totals_by_kind(items: Sequence[Mapping[str, Any]]) -> dict[str, float]:
  rot = 0.0
  rut = 0.0
  gron: float | None = None
  for item in items:
    amount = compute_deduction(item)
    kind = item.get("deduction_type")
    if kind == "rot":
      rot += amount
    elif kind == "rut":
      rut += amount
    elif kind == "gron_teknik":
      gron = (gron or 0.0) + amount
  totals = {"rot": _r2(rot), "rut": _r2(rut)}
  if gron is not None:
    totals["gron_teknik"] = round_ore_double(gron)
  return totals


SCHABLON_WORK_TYPES = ("TRANSPORT", "TVATT")
GRON_TEKNIK_INVOICE_ERRORS = {
  "personnummerMissing": "Personnummer krävs för skattereduktion för grön teknik.",
  "propertyMissing": "Fastighetsbeteckning, eller lägenhetsnummer och bostadsrättsföreningens organisationsnummer, krävs för skattereduktion för grön teknik.",
}


def _has_positive_hours(hours: Any) -> bool:
  return isinstance(hours, (int, float)) and not isinstance(hours, bool) and hours == hours and abs(hours) != float("inf") and hours > 0


def _field(item: Any, key: str) -> Any:
  """A line field off a row dict or a parsed request model (the API schema passes its items)."""
  return item.get(key) if isinstance(item, Mapping) else getattr(item, key, None)


def deduction_line_issues(items: Sequence[Any]) -> list[DeductionLineIssue]:
  """Per-line claim completeness (arbetstyp + arbetstimmar; grön teknik per installation type; no mixing with ROT/RUT)."""
  items = [{k: _field(i, k) for k in ("deduction_type", "line_type", "work_type", "labor_hours")} for i in items]
  issues: list[DeductionLineIssue] = []
  gron_types: dict[str, list[float]] = {}
  gron_first: dict[str, int] = {}
  first_gron: int | None = None
  has_hus = False
  for index, item in enumerate(items):
    if not item.get("deduction_type") or item.get("line_type") == "text":
      continue
    work_type = _trimmed(item.get("work_type")) or None
    hours = item.get("labor_hours")
    hours = to_double(hours) if hours is not None and not isinstance(hours, (int, float)) else hours
    if item["deduction_type"] == "gron_teknik":
      if first_gron is None:
        first_gron = index
      if not work_type:
        issues.append(DeductionLineIssue(index, "work_type", "gronTeknikWorkTypeMissing"))
      elif deduction_type_for_work_type(work_type) != "gron_teknik":
        issues.append(DeductionLineIssue(index, "work_type", "gronTeknikWorkTypeMismatch"))
      else:
        gron_first.setdefault(work_type, index)
        entry = gron_types.setdefault(work_type, [0.0])
        if _has_positive_hours(hours):
          entry[0] += hours
      continue
    has_hus = True
    if not work_type:
      issues.append(DeductionLineIssue(index, "work_type", "workTypeMissing"))
    elif deduction_type_for_work_type(work_type) != item["deduction_type"]:
      issues.append(DeductionLineIssue(index, "work_type", "workTypeMismatch"))
    is_schablon = work_type is not None and work_type in SCHABLON_WORK_TYPES
    if not is_schablon and not _has_positive_hours(hours):
      issues.append(DeductionLineIssue(index, "labor_hours", "hoursMissing"))
  for work_type, entry in gron_types.items():
    if not entry[0] > 0:
      issues.append(DeductionLineIssue(gron_first[work_type], "labor_hours", "gronTeknikHoursMissing"))
  if first_gron is not None and has_hus:
    issues.append(DeductionLineIssue(first_gron, "deduction_type", "gronTeknikMixed"))
  return issues


def validate_deduction_lines(items: Sequence[Mapping[str, Any]]) -> list[str]:
  return list(dict.fromkeys(DEDUCTION_LINE_ERRORS[issue.code] for issue in deduction_line_issues(items)))


@dataclass(slots=True)
class ValidationResult:
  errors: list[str]
  warnings: list[str]


def validate_invoice(
  items: Sequence[Mapping[str, Any]],
  personnummer_provided: bool,
  housing_designation_provided: bool,
  money: Mapping[str, Any] | None = None,
  prior_year: Mapping[str, float] | None = None,
) -> ValidationResult:
  """Skattereduktion prerequisites: errors block creation, warnings (the yearly ceilings) do not."""
  errors: list[str] = []
  warnings: list[str] = []
  has_any = any(item.get("deduction_type") for item in items)
  has_rot = any(item.get("deduction_type") == "rot" for item in items)
  has_gron = any(item.get("deduction_type") == "gron_teknik" for item in items)
  only_gron = has_gron and all(not item.get("deduction_type") or item.get("deduction_type") == "gron_teknik" for item in items)

  if has_any and not personnummer_provided:
    errors.append(GRON_TEKNIK_INVOICE_ERRORS["personnummerMissing"] if only_gron else "Personnummer krävs för ROT/RUT-avdrag.")
  errors.extend(validate_deduction_lines(items))
  if has_rot and not housing_designation_provided:
    errors.append("Fastighetsbeteckning krävs för ROT-avdrag.")
  if has_gron and not housing_designation_provided:
    errors.append(GRON_TEKNIK_INVOICE_ERRORS["propertyMissing"])
  warnings.extend(deduction_cap_warnings(compute_deduction_totals_by_kind(items), money, prior_year))
  return ValidationResult(errors=errors, warnings=warnings)


@dataclass(frozen=True, slots=True)
class _CapWording:
  prior: str
  over_on_its_own: str | None


_HUS_CAP_WORDING = _CapWording("tidigare avdrag i år", None)
_GRON_TEKNIK_CAP_WORDING = _CapWording(
  "tidigare skattereduktion för grön teknik i år",
  "Skatteverket betalar inte ut mer än så per person och år, så den del som överstiger det får kunden betala.",
)


def deduction_cap_warnings(totals: Mapping[str, float], money: Mapping[str, Any] | None = None, prior_year: Mapping[str, float] | None = None) -> list[str]:
  """Yearly-ceiling warnings (ROT 50 000, RUT 75 000, the shared 75 000, grön teknik 50 000), never errors."""
  warnings: list[str] = []
  currency_label = ((money or {}).get("currency") or "SEK").upper()
  to_sek = deduction_sek_converter(money)
  advice = "Kunden behöver kontrollera sitt återstående utrymme själv."
  prior_rot = max(0, (prior_year or {}).get("rot") or 0)
  prior_rut = max(0, (prior_year or {}).get("rut") or 0)
  prior_gron = max(0, (prior_year or {}).get("gron_teknik") or 0)

  def sv_amount(n: float) -> str:
    return intl_decimal(n, locale="sv-SE", minimum_fraction_digits=2, maximum_fraction_digits=2)

  def max_text_of(maximum: int) -> str:
    return f"{intl_decimal(maximum, locale='sv-SE')} kr"

  rot_sek = to_sek(totals["rot"]) if to_sek else None
  rut_sek = to_sek(totals["rut"]) if to_sek else None

  def push(subject: str, amount: float, amount_sek: float | None, prior: float, maximum: int, wording: _CapWording = _HUS_CAP_WORDING) -> None:
    if amount <= 0:
      return
    max_text = max_text_of(maximum)
    prior_text = f" plus {wording.prior} ({sv_amount(prior)} kr)" if prior > 0 else ""
    if amount_sek is None:
      warnings.append(
        f"{subject} på denna faktura ({sv_amount(amount)} {currency_label}) kan inte stämmas av mot "
        + f"årsmaximum {max_text}: fakturan saknar växelkurs. "
        + advice
      )
      return
    if amount_sek + prior <= maximum:
      return
    figure = f"{sv_amount(amount)} kr" if currency_label == "SEK" else f"{sv_amount(amount)} {currency_label} = {sv_amount(amount_sek)} kr"
    kind_advice = wording.over_on_its_own if amount_sek > maximum and wording.over_on_its_own else advice
    warnings.append(f"{subject} på denna faktura ({figure}){prior_text} överstiger årsmaximum {max_text}. " + kind_advice)

  push(DEDUCTION_TYPE_LABELS["rot"]["capSubject"], totals["rot"], rot_sek, prior_rot, ROT_MAX)
  push(DEDUCTION_TYPE_LABELS["rut"]["capSubject"], totals["rut"], rut_sek, prior_rut, RUT_MAX)

  if rot_sek is not None and rut_sek is not None:
    rot_year = rot_sek + prior_rot
    rut_year = rut_sek + prior_rut
    combined = rot_year + rut_year
    both = rot_year > 0 and rut_year > 0
    if both and combined > COMBINED_MAX and rot_year <= ROT_MAX and rut_year <= RUT_MAX:
      this_invoice = round_ore_double(rot_sek + rut_sek)
      prior_sum = prior_rot + prior_rut
      prior_text = f" plus tidigare avdrag i år ({sv_amount(prior_sum)} kr)" if prior_sum > 0 else ""
      warnings.append(
        f"ROT- och RUT-avdragen på denna faktura ({sv_amount(this_invoice)} kr){prior_text} överstiger tillsammans "
        + f"det gemensamma årsmaximum {max_text_of(COMBINED_MAX)}. "
        + advice
      )

  gron = totals.get("gron_teknik") or 0
  push(DEDUCTION_TYPE_LABELS["gron_teknik"]["capSubject"], gron, to_sek(gron) if to_sek else None, prior_gron, GRON_TEKNIK_MAX, _GRON_TEKNIK_CAP_WORDING)
  return warnings
