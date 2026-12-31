"""The Bolagsverket integration's schemas.

The response schemas are the fields of Bolagsverket's answers that are read (port of lib/schemas.ts), checked where the HTTP client
receives them (client.py): a contract drift on Bolagsverket's side is then a clear "unexpected response shape from <endpoint>" and not a
KeyError deep inside the filing. They are loose: an answer keeps its other fields (types.py has the whole payloads).

The request schemas are the bodies of the extension's own routes (index.ts)."""

import math
from datetime import date
from typing import Annotated

from api.common.dates import stockholm_year_month
from api.common.zod import OMIT, ZBool, ZodModel, ZString, email, max_len, min_len, refine, regex, uuid
from api.company_lookup.bolagsverket.types import MAX_HANDLING_BYTES
from api.salary.personnummer import validate_personnummer

# ── Bolagsverket's answers ────────────────────────────────────────────────────────────────────────────────────────


class InlamningTokenSvarSchema(ZodModel):
  """skapa-inlamningtoken (v2.1 and v1.1): the token and the avtalstext gate."""

  token: Annotated[ZString, min_len(1)]
  avtalstext: ZString
  avtalstextAndrad: ZString


class KontrolleraUtfallSchema(ZodModel):
  kod: ZString = OMIT
  text: ZString = OMIT
  typ: ZString = OMIT


class KontrolleraSvarSchema(ZodModel):
  """kontrollera (v2.1): utfall drives the warning and error gate."""

  orgnr: ZString = OMIT
  utfall: list[KontrolleraUtfallSchema] | None = None


class InlamningHandlingsinfoSchema(ZodModel):
  idnummer: Annotated[ZString, min_len(1)]
  sha256checksumma: ZString


class InlamningSvarSchema(ZodModel):
  """inlamning (v2.1): idnummer correlates the webhooks; the checksum and the url are kept on the submission."""

  handlingsinfo: InlamningHandlingsinfoSchema
  url: ZString


class KontrollsummaSvarSchema(ZodModel):
  """skapa-kontrollsumma (v1.1)."""

  kontrollsumma: Annotated[ZString, min_len(1)]
  algoritm: ZString


# ── Request bodies ────────────────────────────────────────────────────────────────────────────────────────────────


def _valid_personnummer(value: str) -> bool:
  """validate_personnummer allows birth years up to 2100; a signatory is born no later than this year."""
  return bool(validate_personnummer(value)["valid"]) and int(value[:4]) <= stockholm_year_month()["year"]


def _real_birth_date(value: str) -> bool:
  """The date exists in the calendar, so a samordningsnummer (day + 60) is refused."""
  try:
    return date(int(value[:4]), int(value[4:6]), int(value[6:8])).year >= 100  # Date.UTC reads the years 0-99 as 19xx
  except ValueError:
    return False


type Personnummer = Annotated[
  ZString,
  regex(r"^\d{12}$", "Personnummer ska normaliseras till 12 siffror"),
  refine(_valid_personnummer, "Ogiltigt personnummer"),
  refine(_real_birth_date, "Ogiltigt födelsedatum"),
]
type _Uuid = Annotated[ZString, uuid()]
type _Email = Annotated[ZString, email()]
type _Name = Annotated[ZString, min_len(1), max_len(100)]
type _KvittensEpost = Annotated[list[_Email], max_len(5)]
# notifieringEpostadresser (API 2.1): the revisor, told that a revisionsberättelse is expected when the årsredovisning is kompletteras.
type _NotifieringEpost = Annotated[list[Annotated[ZString, email(), min_len(6), max_len(250)]], max_len(5)]


class RevisorUndertecknareSchema(ZodModel):
  pnr: Personnummer
  fornamn: _Name
  efternamn: _Name
  epost: _Email


class UndertecknareSchema(ZodModel):
  pnr: Personnummer
  fornamn: _Name
  efternamn: _Name
  roll: _Name
  epost: _Email


class SubmitSchema(ZodModel):
  fiscal_period_id: _Uuid
  annual_report_version_id: _Uuid
  avsandare_pnr: Personnummer
  undertecknare: UndertecknareSchema
  kvittens_epost: _KvittensEpost = OMIT
  notifiering_epost: _NotifieringEpost = OMIT
  accepted_avtalstext_andrad: ZString = OMIT
  ignore_warnings: ZBool = OMIT


class RevisionsberattelseSchema(ZodModel):
  """The revisionsberättelse as its own handling (API 2.1). `fil` is the revisor's iXBRL file, base64 (the API's Handling.fil format);
  the revisor is the undertecknare who signs it at Bolagsverket."""

  fiscal_period_id: _Uuid
  avsandare_pnr: Personnummer
  undertecknare: RevisorUndertecknareSchema
  # base64 of at most MAX_HANDLING_BYTES bytes.
  fil: Annotated[
    ZString,
    min_len(1),
    max_len(math.ceil(MAX_HANDLING_BYTES / 3) * 4),
    regex(r"^[A-Za-z0-9+/]+={0,2}$", "Filen ska vara base64-kodad"),
  ]
  kvittens_epost: _KvittensEpost = OMIT
  notifiering_epost: _NotifieringEpost = OMIT
  accepted_avtalstext_andrad: ZString = OMIT
  ignore_warnings: ZBool = OMIT


class PollSchema(ZodModel):
  fromtidpunkt: ZString = OMIT
