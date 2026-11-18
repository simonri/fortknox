"""From SCB's Je layout to party facts (port of src/lib/parties/scb/map.ts, ported early by parties.api.01).

Codes come from "Variabelbeskrivning API" (SCB:s allmänna företagsregister); labels are Swedish because the dossier
shows them as they are and the register is Swedish by nature.
"""

import re
from dataclasses import dataclass
from typing import Any

from api.common.zod import js_trim


@dataclass(frozen=True, slots=True)
class ScbFact:
  """One register fact (`field`, e.g. 'seat', and its `value`)."""

  field: str
  value: Any
  reference: dict[str, Any] | None = None
  valid_from: str | None = None

  def to_dict(self) -> dict[str, Any]:
    """The TS object: reference and valid_from only when set."""
    out: dict[str, Any] = {"field": self.field, "value": self.value}
    if self.reference is not None:
      out["reference"] = self.reference
    if self.valid_from is not None:
      out["valid_from"] = self.valid_from
    return out


F_SKATT = {"0": "Har aldrig varit registrerat för F-skatt", "1": "Godkänd för F-skatt", "9": "Avregistrerad för F-skatt"}
MOMS = {"0": "Har aldrig varit registrerat för moms", "1": "Momsregistrerad", "3": "Momsregistrerad via representant", "9": "Avregistrerad för moms"}
ARBETSGIVARE = {
  "0": "Har aldrig varit registrerad som arbetsgivare",
  "1": "Registrerad som arbetsgivare",
  "2": "Registrerad som privatarbetsgivare",
  "3": "Registrerad som arbetsgivare via representant",
  "4": "Registrerad som ambassad eller konsulat",
  "9": "Avregistrerad som arbetsgivare",
}
FORETAGSSTATUS = {"0": "Har aldrig varit verksamt", "1": "Verksamt", "9": "Ej verksamt"}
JURIDISK_FORM = {
  "10": "Fysisk person",
  "21": "Enkelt bolag",
  "22": "Partrederi",
  "23": "Värdepappersfond",
  "31": "Handelsbolag eller kommanditbolag",
  "32": "Gruvbolag",
  "41": "Bankaktiebolag",
  "42": "Försäkringsaktiebolag",
  "43": "Europabolag",
  "49": "Aktiebolag",
  "51": "Ekonomisk förening",
  "53": "Bostadsrättsförening",
  "54": "Kooperativ hyresrättsförening",
  "55": "Europakooperativ",
  "61": "Ideell förening",
  "62": "Samfällighet",
  "63": "Registrerat trossamfund",
  "71": "Familjestiftelse",
  "72": "Stiftelse eller fond",
  "81": "Statlig enhet",
  "82": "Kommun",
  "83": "Kommunalförbund",
  "84": "Region",
  "85": "Allmän försäkringskassa",
  "87": "Offentlig korporation eller anstalt",
  "88": "Hypoteksförening",
  "89": "Regional statlig myndighet",
  "91": "Oskiftat dödsbo",
  "92": "Ömsesidigt försäkringsbolag",
  "93": "Sparbank",
  "94": "Understöds- eller försäkringsförening",
  "95": "Arbetslöshetskassa",
  "96": "Utländsk juridisk person",
  "98": "Övrig svensk juridisk person",
  "99": "Juridisk form ej utredd",
}
BOLAGSVERKET_STATUS = {
  "0": "Normalläge",
  "11": "Ackordsförhandling inledd",
  "12": "Ackordsförhandling upphör",
  "13": "Ackordsförhandling upphävd av domstol",
  "20": "Konkurs inledd",
  "21": "Konkurs avslutad",
  "22": "Konkurs avslutad med överskott",
  "24": "Konkurs upphävd av rätt",
  "31": "Likvidation avslutad",
  "32": "Likvidation beslutad",
  "33": "Likvidation fortsätter",
  "34": "Likvidation upphör, verksamheten återupptas",
  "35": "Likvidation upphävd av domstol",
  "36": "Bolaget avfört enligt 13 kap 18 § ABL",
  "37": "Bolaget är avfört",
  "40": "Fusion inledd",
  "41": "Upplöst genom fusion",
  "45": "Fusion tillåten",
  "49": "Fusion pågår",
  "50": "Avförd enligt 17 § handelsregisterlagen",
  "51": "Avförd",
  "52": "Avregistrerad",
  "53": "Avregistrerad på grund av ny innehavare",
  "54": "Avförd på grund av fusion med utländskt företag",
  "60": "Avförd på grund av utländskt företags likvidation eller konkurs",
  "61": "Avförd, verksamheten har upphört",
  "62": "Avförd, filialen saknar verkställande direktör",
  "63": "Avförd enligt domstolsbeslut",
  "64": "Avförd, årsredovisning saknas",
  "70": "Bolaget avfört på egen begäran",
  "71": "Bolaget avfört av Bolagsverket",
  "73": "Avförd",
  "74": "Avförd, omregistrerat till bankaktiebolag",
  "75": "Beslut om ombildning",
  "76": "Tillstånd till ombildning",
  "77": "Avregistrerad på grund av ombildning",
  "78": "Ombildning förfallen",
  "80": "Företagsrekonstruktion inledd",
  "81": "Företagsrekonstruktion upphörd",
  "82": "Företagsrekonstruktion upphävd av domstol",
  "85": "Resolution inledd",
  "86": "Resolution avslutad",
  "87": "Resolution upphävd",
  "90": "Delning pågår",
  "91": "Upplöst genom delning",
  "99": "Övertagande av annat bolag pågår",
}
STORLEKSKLASS = {
  "0": "Uppgift saknas",
  "1": "0 anställda",
  "2": "1 till 4 anställda",
  "3": "5 till 9 anställda",
  "4": "10 till 19 anställda",
  "5": "20 till 49 anställda",
  "6": "50 till 99 anställda",
  "7": "100 till 199 anställda",
  "8": "200 till 499 anställda",
  "9": "500 till 999 anställda",
  "10": "1 000 till 1 499 anställda",
  "11": "1 500 till 1 999 anställda",
  "12": "2 000 till 2 999 anställda",
  "13": "3 000 till 3 999 anställda",
  "14": "4 000 till 4 999 anställda",
  "15": "5 000 till 9 999 anställda",
  "16": "10 000 anställda eller fler",
}

# Bolagsverket statuses that mean "do not treat this as a going concern": distress (ackord, konkurs, likvidation,
# rekonstruktion, resolution) and disappearance (avförd, avregistrerad, upplöst). A fusion or delning in progress is
# not a warning.
BOLAGSVERKET_WARNING_CODES = frozenset(
  {"11", "12", "13", "20", "32", "33", "36", "37", "41", "50", "51", "52", "53", "54", "60", "61", "62", "63", "64", "70", "71", "73", "77", "80", "85", "91"}
)

type ScbCompanyRow = dict[str, Any]

_NOT_KEY = re.compile(r"[^a-z0-9]")
_LEADING_ZEROS = re.compile(r"^0+(?=[0-9])")
_ALL_DIGITS = re.compile(r"^[0-9]+$")
_NON_DIGIT = re.compile(r"[^0-9]")
_ISO_PREFIX = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}")


def js_string(v: Any) -> str:
  """String(v) for the JSON values a row carries."""
  if v is True:
    return "true"
  if v is False:
    return "false"
  if isinstance(v, float):
    return str(int(v)) if v.is_integer() and abs(v) < 1e21 else repr(v)
  return str(v)


def _norm(s: str) -> str:
  return _NOT_KEY.sub("", s.lower())


def _pick(row: ScbCompanyRow, *names: str) -> str | None:
  wanted = {_norm(n) for n in names}
  for k, v in row.items():
    if _norm(k) in wanted:
      if v is None:
        return None
      s = js_trim(js_string(v))
      return None if s == "" else s
  return None


def _strip_zeros(code: str) -> str:
  return _LEADING_ZEROS.sub("", code, count=1) or "0"


def _coded(field: str, code: str | None, table: dict[str, str], extra: dict[str, Any] | None = None, text: str | None = None) -> ScbFact | None:
  if code is None:
    return None
  c = _strip_zeros(code)
  return ScbFact(field=field, value={"code": c, "label": text if text is not None else table.get(c, f"Kod {c}"), **(extra or {})})


def _iso_date(s: str | None) -> str | None:
  if not s:
    return None
  d = _NON_DIGIT.sub("", s)
  if len(d) == 8:
    return f"{d[0:4]}-{d[4:6]}-{d[6:8]}"
  if _ISO_PREFIX.match(s):
    return s[:10]
  return None


def facts_from_scb_company(row: ScbCompanyRow) -> list[ScbFact]:
  """Map one Je row to facts. Unknown or empty variables simply produce nothing."""
  out: list[ScbFact] = []

  def push(f: ScbFact | None) -> None:
    if f is not None:
      out.append(f)

  name = _pick(row, "Företagsnamn", "Foretagsnamn", "Namn")
  if name:
    push(ScbFact(field="legal_name", value=name))
  firma = _pick(row, "Firma")
  if firma and firma != name:
    push(ScbFact(field="trade_name", value=firma))

  # "<name>, kod" carries the code, "<name>" SCB's text. A column without the ", kod" twin is a bare code.
  def code_of(*names: str) -> str | None:
    return _pick(row, *(f"{n}, kod" for n in names), *names)

  def text_of(*names: str) -> str | None:
    t = _pick(row, *names)
    return t if t and not _ALL_DIGITS.match(t) else None

  push(_coded("f_tax", code_of("Fskattstatus", "F-skattstatus"), F_SKATT, text=text_of("Fskattstatus", "F-skattstatus")))
  push(_coded("vat_registration", code_of("Momsstatus"), MOMS, text=text_of("Momsstatus")))
  push(_coded("employer_registration", code_of("Arbetsgivarstatus"), ARBETSGIVARE, text=text_of("Arbetsgivarstatus")))
  push(_coded("company_status", code_of("Företagsstatus", "Foretagsstatus"), FORETAGSSTATUS, text=text_of("Företagsstatus", "Foretagsstatus")))
  push(_coded("legal_form", code_of("Juridisk form"), JURIDISK_FORM, text=text_of("Juridisk form")))
  bv = code_of("Bolagsstatus", "Status hos Bolagsverket")
  push(
    _coded(
      "bolagsverket_status",
      bv,
      BOLAGSVERKET_STATUS,
      {"warning": _strip_zeros(bv) in BOLAGSVERKET_WARNING_CODES} if bv else {},
      text_of("Bolagsstatus", "Status hos Bolagsverket"),
    )
  )
  push(_coded("employees_band", code_of("Stkl", "Storleksklass Anställda"), STORLEKSKLASS, text=text_of("Storleksklass", "Storleksklass Anställda")))

  # A Swedish company registered for moms has VAT number SE + org number + 01 by construction, so the registry's moms
  # flag gives the number itself.
  moms_code = code_of("Momsstatus")
  org = _pick(row, "OrgNr")
  if moms_code in ("1", "3") and org and re.fullmatch(r"[0-9]{10}", org):
    push(ScbFact(field="vat_number", value=f"SE{org}01"))

  sni = _pick(row, "Bransch_1, kod", "Bransch_1", "Bransch", "SNI")
  sni_text = text_of("Bransch_1", "Bransch_1, text", "Bransch")
  if sni and sni[0] in "0123456789":
    push(ScbFact(field="industry", value={"code": sni, "label": sni_text}))

  street = _pick(row, "PostAdress", "Postadress")
  postal = _pick(row, "PostNr", "Postnr", "Postnummer")
  city = _pick(row, "PostOrt", "Postort")
  co = _pick(row, "COAdress", "COadress", "C/O-adress")
  if street or postal or city:
    push(ScbFact(field="postal_address", value={"street": street, "co": co, "postal_code": postal, "city": city}))

  municipality = _pick(row, "Säteskommun, kod", "Sateskommun, kod")
  county = _pick(row, "Säteslän, kod", "Sateslan, kod")
  municipality_name = text_of("Säteskommun", "Sateskommun")
  county_name = text_of("Säteslän", "Sateslan")
  if municipality or county or municipality_name:
    push(ScbFact(field="seat", value={"municipality_code": municipality, "county_code": county, "municipality": municipality_name, "county": county_name}))

  turnover_year = _pick(row, "Omsättning, år", "Omsattning, ar")
  turnover_band = text_of("Storleksklass, oms")
  turnover_code = code_of("Stkl, oms")
  if turnover_band or turnover_code:
    push(ScbFact(field="turnover_band", value={"code": turnover_code, "label": turnover_band, "year": turnover_year}))

  registered = _iso_date(_pick(row, "Registreringsdatum"))
  if registered:
    push(ScbFact(field="registered_at", value=registered))
  started = _iso_date(_pick(row, "Startdatum"))
  if started:
    push(ScbFact(field="active_since", value=started))
  ended = _iso_date(_pick(row, "Slutdatum"))
  if ended:
    push(ScbFact(field="active_until", value=ended))

  phone = _pick(row, "Telefon")
  if phone:
    push(ScbFact(field="phone", value=phone))
  email = _pick(row, "E-post", "Epost", "E-postadress")
  if email:
    push(ScbFact(field="email", value=email))
  workplaces = _pick(row, "Antal arbetsställen", "AntalArbetsstallen", "Antal arbetsstallen")
  if workplaces and _ALL_DIGITS.match(workplaces):
    push(ScbFact(field="workplaces", value=int(workplaces)))

  return out
