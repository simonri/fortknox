"""Schemas for Skatteverket's AGI pre-flight kontrollera endpoints (port of src/lib/salary/agi/kontrollera-schemas.ts).

They match the v1.7 §7 (HU) and §8 (IU) JSON spec and are strict: an unknown property is refused, so a caller cannot
inject fields such as agRegistreradId or a personnummer override into the payload forwarded verbatim to Skatteverket.

Skatteverket's conventions: IDENTITET is 12 digits (orgnr prefixed "16", or personnummer YYYYMMDDXXXX),
redovisningsPeriod is YYYYMM, amounts are whole kronor, and the kryss fields are JSON booleans.
"""

from typing import Annotated

from pydantic import ConfigDict

from api.common.zod import OMIT, RefineCtx, ZBool, ZInt, ZodModel, ZString, gte, lte, refine, regex, zod_refine
from api.documents.js_number import js_parse_int
from api.salary.vaxa_stod import VAXA_STOD_AGI_FIELDS_RETIRED_FROM

# Looser than the XSD pattern in xml_generator (no samordningsnummer arithmetic): Skatteverket refuses a malformed
# value with a clearer felmeddelande; this only keeps an obviously bogus or oversized string from being forwarded.
type _Identitet = Annotated[ZString, regex(r"^\d{12}$", "Förväntat 12-siffrigt IDENTITET (orgnr eller personnummer).")]


def _from_201807(value: str) -> bool:
  parsed = js_parse_int(value)
  return parsed is not None and parsed >= 201807


# The first period the AGI API accepts, the same constraint as xml_generator.
type _Redovisningsperiod = Annotated[
  ZString,
  regex(r"^\d{6}$", "Förväntat YYYYMM."),
  refine(_from_201807, "Redovisningsperioden är tidigare än 201807 (AGI API minimum)."),
]

# Whole kronor up to Skatteverket's BELOPP10 (10-digit) ceiling: larger values are refused here, not forwarded.
type _Amount = Annotated[ZInt, gte(0), lte(9_999_999_999)]

type _SpecNumber = Annotated[ZInt, gte(1), lte(999_999_999)]


class AGIKontrolleraHUSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  agRegistreradId: _Identitet
  redovisningsPeriod: _Redovisningsperiod
  summaSkatteavdr: _Amount = OMIT
  summaArbAvgSlf: _Amount = OMIT
  totalSjuklonekostnad: _Amount = OMIT


VAXA_STOD_RETIRED_MESSAGE = (
  "Växa-stöd (FK062 ForstaAnstalld, FK063 VaxaStod) redovisas inte i arbetsgivardeklarationen från redovisningsperiod 202601. "
  + "Redovisa fulla arbetsgivaravgifter och ansök om återbetalning hos Skatteverket."
)


class AGIKontrolleraIUSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  agRegistreradId: _Identitet
  redovisningsPeriod: _Redovisningsperiod
  betalningsmottagarId: _Identitet
  specifikationsnummer: _SpecNumber

  # Cash and tax: FK011 / FK001.
  kontantErsattningUlagAG: _Amount = OMIT
  avdrPrelSkatt: _Amount = OMIT

  # Benefit amounts, UlagAG variants: FK013, FK018, FK012. Kostförmån has no field of its own: it is summed into FK012
  # with the other benefits (#81).
  skatteplBilformanUlagAG: _Amount = OMIT
  drivmVidBilformanUlagAG: _Amount = OMIT
  skatteplOvrigaFormanerUlagAG: _Amount = OMIT

  # Housing benefit kryss: FK041, FK043.
  bostadsformanSmahusUlagAG: ZBool = OMIT
  bostadsformanEjSmahusUlagAG: ZBool = OMIT

  # UlagEA variants, underlag for the recipient's egenavgifter, where an F-skatt payee's pay and benefits are declared
  # (Fältlista 1.1.18.1, #82): FK125, FK127, FK128, FK126, FK123, FK124. Names per Tjänstebeskrivning
  # Arbetsgivardeklaration inlämning 8.2. As for FK041/FK043, the housing flags carry no amount: the förmånsvärde goes
  # in FK126 (kontroll S_157, which Skatteverket answers in kontrollsvar).
  kontantErsattningUlagEA: _Amount = OMIT
  skatteplBilformanUlagEA: _Amount = OMIT
  drivmVidBilformanUlagEA: _Amount = OMIT
  skatteplOvrigaFormanerUlagEA: _Amount = OMIT
  bostadsformanSmahusUlagEA: ZBool = OMIT
  bostadsformanEjSmahusUlagEA: ZBool = OMIT

  # Ej UlagSA variants, pay that is no underlag for socialavgifter: FK131, FK133, FK134, FK132, FK137, FK138.
  kontantErsattningEjUlagSA: _Amount = OMIT
  skatteplBilformanEjUlagSA: _Amount = OMIT
  drivmVidBilformanEjUlagSA: _Amount = OMIT
  skatteplOvrigaFormanerEjUlagSA: _Amount = OMIT
  bostadsformanSmahusEjUlagSA: ZBool = OMIT
  bostadsformanEjSmahusEjUlagSA: ZBool = OMIT

  # Flags: FK048, FK062 and FK063 (last valid period 202512), FK205.
  formanHarJusterats: ZBool = OMIT
  forstaAnstalld: ZBool = OMIT
  vaxaStod: ZBool = OMIT
  borttag: ZBool = OMIT

  @zod_refine
  def _mutually_exclusive(self) -> "AGIKontrolleraIUSchema":
    ctx = RefineCtx()
    if self.forstaAnstalld is True and self.vaxaStod is True:
      ctx.add("FK062 (ForstaAnstalld) och FK063 (VaxaStod) är ömsesidigt uteslutande.", ["vaxaStod"])
    ctx.done()
    return self

  @zod_refine
  def _vaxa_stod_retired(self) -> "AGIKontrolleraIUSchema":
    # Växa-stöd left the AGI with redovisningsperiod 202601 (Lag 2025:1334, api.salary.vaxa_stod): the fields stay for
    # the periods they were valid in, and a later claim is refused with the rule instead of Skatteverket's verdict.
    # parseInt's NaN compares false, so an unparseable period (already refused by its own checks) is not exempt.
    period = js_parse_int(self.redovisningsPeriod) if isinstance(self.redovisningsPeriod, str) else None
    if period is not None and period < VAXA_STOD_AGI_FIELDS_RETIRED_FROM:
      return self
    ctx = RefineCtx()
    for field in ("forstaAnstalld", "vaxaStod"):
      if getattr(self, field) is True:
        ctx.add(VAXA_STOD_RETIRED_MESSAGE, [field])
    ctx.done()
    return self
