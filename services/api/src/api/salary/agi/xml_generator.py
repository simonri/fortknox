"""AGI XML generator, arbetsgivardeklaration på individnivå (port of src/lib/salary/agi/xml-generator.ts).

Skatteverket's schema http://xmls.skatteverket.se/se/skatteverket/da/instans/schema/1.1: one HU (FK497 SummaSkatteavdr,
FK487 SummaArbAvgSlf, FK471/FK476 regionalt stöd), one IU per employee (FK215, FK570, the cash and benefit fields of
its underlag family, FK001 on every IU that is not a borttag (kontroll S_183), FK205 Borttag tombstones) and, from
period 202501, one Frånvarouppgift per VAB/parental day in the period's first declaration only (ba_824). The inputs
keep the TS interfaces' camelCase keys (AGICompanyData, AGIEmployeeData, AGITotals). Amounts are whole kronor with the
öre dropped. Byte-exact against the TS (tests/parity/salary/agi_xml).

An employee's `underlag` names what cash and benefits are underlag for: 'arbetsgivaravgifter' (the default),
'egenavgifter' (a mottagare med F-skatt, SAL 3 kap. 8 §) or 'ej_socialavgifter' (pay that is no underlag for
socialavgifter, e.g. under 1 000 kr in the year, SAL 2 kap. 14 §). `benefitCar` and `benefitOther` are declared even
at 0: a benefit the employee paid in full is still reported (Teknisk beskrivning 1.1.18.2 avsnitt 5.3). Kostförmån has
no field of its own and belongs in `benefitOther` (FK012).

FK570 (specifikationsnummer) must stay constant per employee: Skatteverket matches corrections on it. FK499
TotalSjuklonekostnad and the växa-stöd fields FK062/FK063 are never emitted (no valid period for a run made here).
"""

import math
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import structlog

from api.common.invariants.org_number import FilingIdentityError, is_org_number_shaped, to_redovisare12
from api.common.js_error import UNDEFINED, js_str, js_trim
from api.common.js_json import js_number
from api.common.xml import escape_xml
from api.companies.service import EntityType
from api.money import js_math_round, to_double, truncate_to_whole_kronor
from api.salary.js_format import js_to_fixed
from api.salary.payment.pain001_generator import js_to_fixed2
from api.salary.personnummer import decrypt_personnummer
from api.settings import settings

INSTANS_NS = "http://xmls.skatteverket.se/se/skatteverket/da/instans/schema/1.1"
KOMPONENT_NS = "http://xmls.skatteverket.se/se/skatteverket/da/komponent/schema/1.1"

# Programnamn: the software identifier in every submission, kept stable across rebrands (a wire identifier).
AGI_PROGRAMNAMN = "gnubok"

# The smallest period the AGI API accepts (Tjänstebeskrivning v1.7 §6.3).
AGI_MIN_PERIOD_YYYYMM = 201807

# File-size ceilings (v1.7 §1): 100 MB on the test environment, 300 MB in production.
AGI_TEST_MAX_BYTES = 100 * 1024 * 1024
AGI_PROD_MAX_BYTES = 300 * 1024 * 1024

log = structlog.get_logger("salary.agi.xml-generator")


class AGIIncompleteDataError(Exception):
  """Required AGI data is missing: the message tells the user which field to fill in."""

  def __init__(self, message: str, missing_fields: list[str]) -> None:
    super().__init__(message)
    self.missing_fields = missing_fields


class AGIPayloadTooLargeError(Exception):
  def __init__(self, message: str, size_bytes: int, limit_bytes: int) -> None:
    super().__init__(message)
    self.size_bytes = size_bytes
    self.limit_bytes = limit_bytes


class AGIPersonnummerError(Exception):
  """A personnummer that does not decrypt: the TS's plain Error."""


def _now_iso() -> str:
  """`new Date().toISOString()` without the fraction and the Z (the Skapad timestamp)."""
  return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S")


# Where each required field is filled in, by the labels the settings pages show. The kontaktperson for skatteärenden
# is what the AGI files with; telefon and e-post fall back to the company's own.
_COMPANY_FIELD_PLACES: dict[str, str] = {
  "organisationsnummer": "organisationsnummer under Inställningar → Företagsuppgifter",
  "kontaktperson (namn)": "namn under Inställningar → Moms och skatt → Kontaktperson för skatteärenden",
  "telefon": "telefon under Inställningar → Moms och skatt → Kontaktperson för skatteärenden (eller Telefon under Inställningar → Företagsuppgifter)",
  "e-post": "e-post under Inställningar → Moms och skatt → Kontaktperson för skatteärenden (eller E-post under Inställningar → Företagsuppgifter)",
}


def find_missing_company_data(company: Mapping[str, Any]) -> AGIIncompleteDataError | None:
  """The company data an AGI cannot be filed without, as the error naming each missing field and where to fill it in;
  None when nothing is missing. Generation raises it; the staging doors answer it before anyone is asked to approve a
  generation that would fail (crm#1435)."""
  missing: list[str] = []
  if not is_org_number_shaped(company["orgNumber"]):
    missing.append("organisationsnummer")
  if not js_trim(company["contactName"]):
    missing.append("kontaktperson (namn)")
  if not js_trim(company["contactPhone"]):
    missing.append("telefon")
  if not js_trim(company["contactEmail"]):
    missing.append("e-post")
  if not missing:
    try:
      _to_identitet(company["orgNumber"], company["entityType"])
    except AGIIncompleteDataError as err:
      return err
    return None
  return AGIIncompleteDataError(
    f"AGI kan inte genereras, följande uppgifter saknas: {', '.join(missing)}. Fyll i {'; '.join(_COMPANY_FIELD_PLACES[f] for f in missing)}.",
    missing,
  )


def _is_js_integer(value: Any) -> bool:
  """Number.isInteger."""
  if isinstance(value, bool) or value is None or value is UNDEFINED:
    return False
  if isinstance(value, int):
    return True
  try:
    x = to_double(value)
  except (TypeError, ValueError, ArithmeticError):
    return False
  return math.isfinite(x) and x == math.trunc(x)


def _assert_required_period(year: Any, month: Any) -> None:
  if not _is_js_integer(year) or not _is_js_integer(month) or to_double(month) < 1 or to_double(month) > 12:
    raise AGIIncompleteDataError(f"Ogiltig redovisningsperiod: {js_str(year)}-{js_str(month)}. Ange ett giltigt år och månad (1-12).", ["redovisningsperiod"])
  yyyymm = to_double(year) * 100 + to_double(month)
  if yyyymm < AGI_MIN_PERIOD_YYYYMM:
    raise AGIIncompleteDataError(
      f"Redovisningsperioden {js_str(year)}-{js_str(month).rjust(2, '0')} är tidigare än "
      + f"{AGI_MIN_PERIOD_YYYYMM // 100}-{AGI_MIN_PERIOD_YYYYMM % 100:02d}, "
      + "som är den tidigaste period Skatteverkets AGI-API accepterar (Tjänstebeskrivning v1.7 §6.3). "
      + "Kontrollera att lönekörningens period är korrekt.",
      ["redovisningsperiod"],
    )


def _resolve_skatteverket_env() -> str:
  """'production' only for an explicit production value: a missing or unrecognised one fails closed to the stricter
  test ceiling."""
  raw = (settings.SKATTEVERKET_ENV or "").strip().lower()
  if raw in ("production", "prod"):
    return "production"
  if raw == "test":
    return "test"
  if raw:
    log.warning(f"SKATTEVERKET_ENV='{raw}' is not 'test' | 'production'; defaulting to 'test' (stricter limits).")
  return "test"


def _assert_payload_size(xml: str) -> None:
  size = len(xml.encode("utf-8"))
  limit = AGI_PROD_MAX_BYTES if _resolve_skatteverket_env() == "production" else AGI_TEST_MAX_BYTES
  if size > limit:
    mb = js_to_fixed(size / (1024 * 1024), 1)
    limit_mb = limit // (1024 * 1024)
    raise AGIPayloadTooLargeError(
      f"AGI XML är för stort ({mb} MB). Skatteverkets gräns för denna miljö är {limit_mb} MB "
      + "(Tjänstebeskrivning v1.7 §1). Dela upp inlämningen i mindre paket per arbetsgivare eller period.",
      size,
      limit,
    )


# Skatteverket's IDENTITET pattern from the AGI XSD: a 12-digit personnummer/samordningsnummer, or "16" + a 10-digit
# organisationsnummer. As in the TS, `^` binds only the first alternative and `$` the last (search, as RegExp.test).
IDENTITET_PATTERN = re.compile(
  r"^(((19|20)[0-9][0-9])((((01|03|05|07|08|10|12)(6[1-9]|7[0-9]|8[0-9]|9[0-1]))|((04|06|09|11)(6[1-9]|7[0-9]|8[0-9]|90))|((02)(6[1-9]|7[0-9]|8[0-8])))"
  + r"|00[6-9][0-9]|[0-9][0-9]60)|(((19|20)(04|08|12|16|20|24|28|32|36|40|44|48|52|56|60|64|68|72|76|80|84|88|92|96)(0289))|(20000289)))"
  + r"(00[1-9]|0[1-9][0-9]|[1-9][0-9][0-9])[0-9]|16(1[0-9]|2[0-9]|3[0-9]|5[0-9]|6[0-4]|66|68|7[0-9]|8[0-9]|9[0-9])[2-9]\d{7}"
  + r"|((((19|20)[0-9][0-9])(((01|03|05|07|08|10|12)(0[1-9]|1[0-9]|2[0-9]|3[0-1]))|((04|06|09|11)(0[1-9]|1[0-9]|2[0-9]|30))|((02)(0[1-9]|1[0-9]|2[0-8]))))"
  + r"|(((19|20)(04|08|12|16|20|24|28|32|36|40|44|48|52|56|60|64|68|72|76|80|84|88|92|96)(0229))|(20000229)))(00[1-9]|0[1-9][0-9]|[1-9][0-9][0-9])[0-9]$",
  re.ASCII,
)


def _to_identitet(raw: str, entity_type: EntityType) -> str:
  """The company's identity as the 12-character IDENTITET: to_redovisare12, the conversion every filing shares, so an
  enskild firma stored in 10-digit form takes the owner's birth century here as on the VAT return."""
  try:
    candidate = to_redovisare12(raw, entity_type)
    if IDENTITET_PATTERN.search(candidate):
      return candidate
    raise FilingIdentityError()
  except FilingIdentityError as err:
    raise AGIIncompleteDataError(str(err), ["organisationsnummer"]) from err


# Each underlag's field family, (faltkod, XML element), per Bilaga Fältlista 1.1.18.1.
type _Field = tuple[str, str]
_UNDERLAG_FIELDS: dict[str, dict[str, _Field]] = {
  "arbetsgivaravgifter": {
    "cash": ("011", "KontantErsattningUlagAG"),
    "other": ("012", "SkatteplOvrigaFormanerUlagAG"),
    "car": ("013", "SkatteplBilformanUlagAG"),
    "fuel": ("018", "DrivmVidBilformanUlagAG"),
    "smahus": ("041", "BostadsformanSmahusUlagAG"),
    "ej_smahus": ("043", "BostadsformanEjSmahusUlagAG"),
  },
  "egenavgifter": {
    "cash": ("125", "KontantErsattningUlagEA"),
    "other": ("126", "SkatteplOvrigaFormanerUlagEA"),
    "car": ("127", "SkatteplBilformanUlagEA"),
    "fuel": ("128", "DrivmVidBilformanUlagEA"),
    "smahus": ("123", "BostadsformanSmahusUlagEA"),
    "ej_smahus": ("124", "BostadsformanEjSmahusUlagEA"),
  },
  "ej_socialavgifter": {
    "cash": ("131", "KontantErsattningEjUlagSA"),
    "other": ("132", "SkatteplOvrigaFormanerEjUlagSA"),
    "car": ("133", "SkatteplBilformanEjUlagSA"),
    "fuel": ("134", "DrivmVidBilformanEjUlagSA"),
    "smahus": ("137", "BostadsformanSmahusEjUlagSA"),
    "ej_smahus": ("138", "BostadsformanEjSmahusEjUlagSA"),
  },
}

# The first redovisningsperiod that takes Frånvarouppgift (Bilaga Kontroller 1.1.18.1, ba_820).
FRANVARO_FIRST_PERIOD = 202501


def franvarouppgift_count(period_year: int, period_month: int, employees: Sequence[Mapping[str, Any]]) -> int:
  """How many Frånvarouppgift elements the period's first declaration carries for these IUs: none before
  FRANVARO_FIRST_PERIOD and none for a removed IU. generate_agi_xml emits exactly these, unless that first declaration
  is filed."""
  if period_year * 100 + period_month < FRANVARO_FIRST_PERIOD:
    return 0
  return sum(0 if emp.get("removed") else len(emp.get("absenceEvents") or []) for emp in employees)


def _present(value: Any) -> bool:
  return value is not None and value is not UNDEFINED


def _gt0(value: Any) -> bool:
  """`value > 0` (and `value && value > 0`) of a JS number: undefined, null and NaN are not."""
  return _present(value) and to_double(value) > 0


def _declared_at_zero(value: Any) -> bool:
  """`typeof value === 'number' && value >= 0`."""
  return isinstance(value, int | float | Decimal) and not isinstance(value, bool) and to_double(value) >= 0


def format_amount(amount: Any) -> str:
  """Whole kronor, öre dropped (öretal bortfaller, SFF 2011:1261 22 kap. 1 §): truncation, never rounding."""
  whole = to_double(truncate_to_whole_kronor(amount))
  if math.isnan(whole):
    return "NaN"
  if math.isinf(whole):
    return "Infinity" if whole > 0 else "-Infinity"
  return js_number(whole)


def format_hours(hours: Any) -> str:
  """FK825/FK827 hours: 0.01-24.00, two decimals at most, a whole hour without trailing zeros ("8", not "8.00")."""
  h = to_double(hours)
  if math.isnan(h):
    return "NaN"
  clamped = max(0.01, min(24.0, h))
  rounded = js_math_round(clamped * 100) / 100
  if rounded == math.trunc(rounded):
    return js_number(rounded)
  return js_to_fixed2(rounded).rstrip("0").removesuffix(".")


def _decrypt(emp: Mapping[str, Any]) -> str:
  return decrypt_personnummer(emp["personnummer"])


def generate_agi_xml(
  company: Mapping[str, Any],
  employees: list[Mapping[str, Any]],
  totals: Mapping[str, Any],
  first_declaration_filed: bool = False,
  *,
  now: Callable[[], str] = _now_iso,
) -> str:
  """The AGI XML for one period. Raises AGIIncompleteDataError for a missing org number, contact detail, period or
  FK570; never emits partial XML Skatteverket would reject.

  `first_declaration_filed`: the period's first declaration is already filed, so this one is a rättelse and carries no
  Frånvarouppgift. A file that breaks ba_824 (Bilaga Kontroller 1.1.18.1) is not uploaded at all."""
  missing = find_missing_company_data(company)
  if missing is not None:
    raise missing
  _assert_required_period(company["periodYear"], company["periodMonth"])

  org = _to_identitet(company["orgNumber"], company["entityType"])
  period = f"{js_str(company['periodYear'])}{js_str(company['periodMonth']).rjust(2, '0')}"
  created_at = now()

  lines: list[str] = ['<?xml version="1.0" encoding="UTF-8"?>']
  lines.append(f'<Skatteverket omrade="Arbetsgivardeklaration" xmlns="{INSTANS_NS}" xmlns:gem="{KOMPONENT_NS}">')

  contact = [
    f"<gem:Namn>{escape_xml(company['contactName'])}</gem:Namn>",
    f"<gem:Telefon>{escape_xml(company['contactPhone'])}</gem:Telefon>",
    f"<gem:Epostadress>{escape_xml(company['contactEmail'])}</gem:Epostadress>",
  ]
  lines.append("  <gem:Avsandare>")
  lines.append(f"    <gem:Programnamn>{AGI_PROGRAMNAMN}</gem:Programnamn>")
  lines.append(f"    <gem:Organisationsnummer>{org}</gem:Organisationsnummer>")
  lines.append("    <gem:TekniskKontaktperson>")
  lines += [f"      {c}" for c in contact]
  lines.append("    </gem:TekniskKontaktperson>")
  lines.append(f"    <gem:Skapad>{created_at}</gem:Skapad>")
  lines.append("  </gem:Avsandare>")

  lines.append("  <gem:Blankettgemensamt>")
  lines.append("    <gem:Arbetsgivare>")
  lines.append(f"      <gem:AgRegistreradId>{org}</gem:AgRegistreradId>")
  lines.append("      <gem:Kontaktperson>")
  lines += [f"        {c}" for c in contact]
  lines.append("      </gem:Kontaktperson>")
  lines.append("    </gem:Arbetsgivare>")
  lines.append("  </gem:Blankettgemensamt>")

  def arende() -> None:
    lines.append("  <gem:Blankett>")
    lines.append("    <gem:Arendeinformation>")
    lines.append(f"      <gem:Arendeagare>{org}</gem:Arendeagare>")
    lines.append(f"      <gem:Period>{period}</gem:Period>")
    lines.append("    </gem:Arendeinformation>")
    lines.append("    <gem:Blankettinnehall>")

  def close_blankett() -> None:
    lines.append("    </gem:Blankettinnehall>")
    lines.append("  </gem:Blankett>")

  # Huvuduppgift
  arende()
  lines.append("      <gem:HU>")
  lines.append("        <gem:ArbetsgivareHUGROUP>")
  lines.append(f'          <gem:AgRegistreradId faltkod="201">{org}</gem:AgRegistreradId>')
  lines.append("        </gem:ArbetsgivareHUGROUP>")
  lines.append(f'        <gem:RedovisningsPeriod faltkod="006">{period}</gem:RedovisningsPeriod>')
  if _gt0(totals.get("totalTax")):
    lines.append(f'        <gem:SummaSkatteavdr faltkod="497">{format_amount(totals["totalTax"])}</gem:SummaSkatteavdr>')
  if _gt0(totals.get("totalAvgifterAmount")):
    lines.append(f'        <gem:SummaArbAvgSlf faltkod="487">{format_amount(totals["totalAvgifterAmount"])}</gem:SummaArbAvgSlf>')
  # FK471/FK476 regionalt stöd, both or neither (kontroll S_106/S_108). FK487 already carries the avgift after the
  # avdrag (IK587, B_006).
  regional = totals.get("regionalSupport")
  if regional and _gt0(regional["deduction"]):
    lines.append(f'        <gem:UlagRegionaltStod faltkod="471">{format_amount(regional["underlag"])}</gem:UlagRegionaltStod>')
    lines.append(f'        <gem:AvdragRegionaltStod faltkod="476">{format_amount(regional["deduction"])}</gem:AvdragRegionaltStod>')
  lines.append("      </gem:HU>")
  close_blankett()

  # Individuppgifter
  for emp in employees:
    spec = emp.get("specificationNumber")
    if not _is_js_integer(spec) or to_double(spec) < 1:
      raise AGIIncompleteDataError(
        "Anställd saknar giltigt specifikationsnummer (FK570). "
        + "Specifikationsnumret måste vara ett heltal ≥ 1 och stabilt över korrigeringar. "
        + "Kontrollera fältet specification_number på den anställdes profil.",
        ["specifikationsnummer"],
      )
    try:
      pnr = _decrypt(emp)
    except Exception as err:
      raise AGIPersonnummerError(
        f"Kunde inte dekryptera personnummer för anställd med FK570={js_str(spec)}. AGI kan inte genereras utan giltigt personnummer."
      ) from err

    arende()
    lines.append("      <gem:IU>")
    lines.append("        <gem:ArbetsgivareIUGROUP>")
    lines.append(f'          <gem:AgRegistreradId faltkod="201">{org}</gem:AgRegistreradId>')
    lines.append("        </gem:ArbetsgivareIUGROUP>")
    lines.append("        <gem:BetalningsmottagareIUGROUP>")
    lines.append("          <gem:BetalningsmottagareIDChoice>")
    lines.append(f'            <gem:BetalningsmottagarId faltkod="215">{pnr}</gem:BetalningsmottagarId>')
    lines.append("          </gem:BetalningsmottagareIDChoice>")
    lines.append("        </gem:BetalningsmottagareIUGROUP>")
    lines.append(f'        <gem:RedovisningsPeriod faltkod="006">{period}</gem:RedovisningsPeriod>')
    lines.append(f'        <gem:Specifikationsnummer faltkod="570">{js_str(spec)}</gem:Specifikationsnummer>')

    if emp.get("removed"):
      lines.append('        <gem:Borttag faltkod="205">1</gem:Borttag>')
      lines.append("      </gem:IU>")
      close_blankett()
      continue

    fields = _UNDERLAG_FIELDS[emp.get("underlag") or "arbetsgivaravgifter"]

    def emit(key: str, value: str, fields: dict[str, _Field] = fields) -> None:
      code, elem = fields[key]
      lines.append(f'        <gem:{elem} faltkod="{code}">{value}</gem:{elem}>')

    if _gt0(emp.get("grossSalary")):
      emit("cash", format_amount(emp["grossSalary"]))
    # FK001 on every IU that is not a borttag, 0 when no tax was withheld (kontroll S_183, crm#1265).
    lines.append(f'        <gem:AvdrPrelSkatt faltkod="001">{format_amount(emp["taxWithheld"])}</gem:AvdrPrelSkatt>')
    has_car = _declared_at_zero(emp.get("benefitCar"))
    if has_car:
      emit("car", format_amount(emp["benefitCar"]))
    if _gt0(emp.get("benefitFuel")):
      emit("fuel", format_amount(emp["benefitFuel"]))
    # Housing FLAGS (KRYSS): the krona-amount is in benefitOther.
    if emp.get("housingBenefit") in ("smahus", "ej_smahus"):
      emit(emp["housingBenefit"], "1")
    has_other = _declared_at_zero(emp.get("benefitOther"))
    if has_other:
      emit("other", format_amount(emp["benefitOther"]))
    # Kontroll S_017 rejects FK048 without an övriga-förmåner or bilförmån amount on the IU (#82).
    if emp.get("benefitsAdjusted") and (has_other or has_car):
      lines.append('        <gem:FormanHarJusterats faltkod="048">1</gem:FormanHarJusterats>')
    # The only trace a tax-free milersättning or traktamente leaves in the AGI.
    if emp.get("mileageAllowancePaid"):
      lines.append('        <gem:Bilersattning faltkod="050">1</gem:Bilersattning>')
    if emp.get("traktamentePaid"):
      lines.append('        <gem:Traktamente faltkod="051">1</gem:Traktamente>')
    lines.append("      </gem:IU>")
    close_blankett()

  # Frånvarouppgifter (VAB/parental per day, FK821-827): from period 202501 (ba_820), only with the period's first
  # declaration (ba_824). Every field is a direct child: the schema has no wrapper element (PH 217).
  if to_double(company["periodYear"]) * 100 + to_double(company["periodMonth"]) >= FRANVARO_FIRST_PERIOD and not first_declaration_filed:
    for emp in employees:
      events = emp.get("absenceEvents")
      if not events or emp.get("removed"):
        continue
      try:
        pnr = _decrypt(emp)
      except Exception:
        continue
      # Stable order: by date, then the stored (never renumbered) specifikationsnummer.
      for ev in sorted(events, key=lambda e: (e["date"], to_double(e["specifikationsnummer"]))):
        is_vab = ev["type"] == "vab"
        franvaro_typ = "TILLFALLIG_FORALDRAPENNING" if is_vab else "FORALDRAPENNING"
        hours_element = "FranvaroTimmarTFP" if is_vab else "FranvaroTimmarFP"
        hours_code = "825" if is_vab else "827"
        lines.append("  <gem:Franvarouppgift>")
        lines.append(f'    <gem:AgRegistreradId faltkod="201">{org}</gem:AgRegistreradId>')
        lines.append(f'    <gem:RedovisningsPeriod faltkod="006">{period}</gem:RedovisningsPeriod>')
        lines.append(f'    <gem:FranvaroDatum faltkod="821">{ev["date"]}</gem:FranvaroDatum>')
        lines.append(f'    <gem:BetalningsmottagarId faltkod="215">{pnr}</gem:BetalningsmottagarId>')
        lines.append(f'    <gem:FranvaroSpecifikationsnummer faltkod="822">{js_str(ev["specifikationsnummer"])}</gem:FranvaroSpecifikationsnummer>')
        lines.append(f'    <gem:FranvaroTyp faltkod="823">{franvaro_typ}</gem:FranvaroTyp>')
        lines.append(f'    <gem:{hours_element} faltkod="{hours_code}">{format_hours(ev["hours"])}</gem:{hours_element}>')
        lines.append("  </gem:Franvarouppgift>")

  lines.append("</Skatteverket>")
  xml = "\n".join(lines)
  _assert_payload_size(xml)
  return xml


def build_individuppgifter_snapshot(employees: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """agi_declarations.individuppgifter: per IU its FK570, the headline amounts and the borttag flag, no personnummer in
  clear or sealed (GDPR Art. 25: xml_content is the record of what was filed)."""
  return [
    {
      "specificationNumber": emp.get("specificationNumber"),
      "grossSalary": emp.get("grossSalary"),
      "taxWithheld": emp.get("taxWithheld"),
      "avgifterBasis": emp.get("avgifterBasis"),
      "removed": emp.get("removed") if emp.get("removed") is not None else False,
    }
    for emp in employees
  ]
