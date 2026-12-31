"""The payloads of Bolagsverket's REST services for digital inlämning av årsredovisning (port of
src/extensions/general/bolagsverket/types.ts), written by hand from Teknisk guide v3.4 (GUIDE 5 and the traffic examples of 8)
and Anslutningsanvisning v1.7.

The official OpenAPI 2.0 servicespecifikationer win where they differ (GUIDE 5.1)."""

from typing import Literal, TypedDict

type BolagsverketEnvironment = Literal["test", "accept", "prod"]

type HandlingTyp = Literal["arsredovisning_komplett", "arsredovisning_kompletteras", "revisionsberattelse"]

MAX_HANDLING_BYTES = 5 * 1024 * 1024
"""Bolagsverket's maximum document size (felkod 5006; submission-service.ts exports it)."""

type RevisionKrav = Literal["ja", "nej", "uppgift_saknas"]

# ── hamta-arsredovisningsinformation/v1.4 ─────────────────────────────────────────────────────────────────────────


# `from` is a Python keyword, so the periods are declared by call.
Rakenskapsperiod = TypedDict("Rakenskapsperiod", {"from": str, "tom": str})
GrunduppgifterRakenskapsperiod = TypedDict(
  "GrunduppgifterRakenskapsperiod",
  {"from": str, "tom": str, "kravPaRevisionsberattelse": RevisionKrav, "revisorsplikt": RevisionKrav},
)


class Funktion(TypedDict):
  kod: str
  text: str


class GrunduppgifterForetradare(TypedDict):
  fornamn: str
  namn: str
  personnummer: str | None
  annanIdentitet: str | None
  funktioner: list[Funktion]


class ForetagsStatus(TypedDict, total=False):
  kod: str
  text: str


class GrunduppgifterSvar(TypedDict):
  orgnr: str
  lopnummer: int | None
  namn: str
  status: list[ForetagsStatus]
  rakenskapsperioder: list[GrunduppgifterRakenskapsperiod]
  foretradare: list[GrunduppgifterForetradare]


type ArendestatusTyp = Literal[
  "arsred_inkommen",
  "arsred_forelaggande_skickat",
  "arsred_komplettering_inkommen",
  "arsred_registrerad",
  "arsred_avslutad_ej_registrerad",
  "arsred_saknas",
]


class ArendestatusSvar(TypedDict):
  orgnr: str
  namn: str
  hamtat: str
  tidpunkt: str | None
  typ: ArendestatusTyp
  arendenummer: str | None
  rakenskapsperiod: Rakenskapsperiod | None


# ── skapa-inlamningtoken (v2.1) ───────────────────────────────────────────────────────────────────────────────────


class InlamningTokenSvar(TypedDict):
  """`avtalstext` must be shown to and accepted by the user per company, and again when `avtalstextAndrad` changes
  (GUIDE 4.2, 5.3.1)."""

  token: str
  avtalstext: str
  avtalstextAndrad: str


# ── kontrollera (v2.1) ────────────────────────────────────────────────────────────────────────────────────────────


class TekniskInformation(TypedDict):
  meddelande: str | None
  element: str | None
  varde: str | None


class KontrolleraUtfall(TypedDict):
  kod: str
  text: str
  typ: str
  tekniskinformation: list[TekniskInformation] | None


class KontrolleraSvar(TypedDict):
  orgnr: str
  utfall: list[KontrolleraUtfall] | None


# ── inlamning (v2.1) ──────────────────────────────────────────────────────────────────────────────────────────────


class InlamningHandlingsinfo(TypedDict):
  typ: HandlingTyp
  dokumentlangd: int
  idnummer: str
  sha256checksumma: str


class InlamningSvar(TypedDict):
  orgnr: str
  avsandare: str
  undertecknare: str
  handlingsinfo: InlamningHandlingsinfo
  url: str


# ── skapa-kontrollsumma (v1.1) ────────────────────────────────────────────────────────────────────────────────────


class KontrollsummaSvar(TypedDict):
  kontrollsumma: str
  algoritm: str


# ── handelser (v2.0) ──────────────────────────────────────────────────────────────────────────────────────────────


class HandelseKontrollsumma(TypedDict):
  digest: str
  algoritm: str
  upplysning: str | None


class _HandelseHandling(TypedDict):
  handling: Literal["arsredovisning", "revisionsberattelse"]
  idnummer: str


class HandelseHandling(_HandelseHandling, total=False):
  kontrollsumma: HandelseKontrollsumma | None


class _HandelseData(TypedDict):
  version: str
  status: ArendestatusTyp | Literal["test"]


class HandelseData(_HandelseData, total=False):
  handlingsinfo: list[HandelseHandling]


class HandelseMeddelande(TypedDict):
  """`id` is the orgnr the event concerns; `nr` its sequence number per company, -1 for the subscription test message."""

  typ: str
  id: str
  nr: int
  tid: str
  data: HandelseData


class HamtaHandelserSvar(TypedDict):
  meddelanden: list[HandelseMeddelande]


# ── submission rows (arsredovisning_submissions) ──────────────────────────────────────────────────────────────────

type SubmissionStatus = Literal[
  "draft", "kontrollerad", "sending", "uploaded", "unknown", "inkommen", "forelagd", "komplettering", "registrerad", "avslutad", "error"
]


class ArsredovisningSubmission(TypedDict):
  """A row as PostgREST carried it."""

  id: str
  company_id: str
  user_id: str
  fiscal_period_id: str
  annual_report_version_id: str | None
  handling_typ: HandlingTyp
  taxonomy_version: str
  entry_point: str
  environment: BolagsverketEnvironment
  status: SubmissionStatus
  undertecknare_namn: str | None
  undertecknare_epost: str | None
  idnummer: str | None
  sha256_checksumma: str | None
  kontrollsumma: str | None
  bolagsverket_url: str | None
  kontrollera_utfall: list[KontrolleraUtfall] | None
  dokument_id: str | None
  error_message: str | None
  uploaded_at: str | None
  registered_at: str | None
  created_at: str
  updated_at: str
