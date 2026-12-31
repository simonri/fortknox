"""Filing an årsredovisning at Bolagsverket (src/extensions/general/bolagsverket/lib/submission-service.ts).

company_lookup.api.01 part 1 ported what the routes in extension.py need of it: the domain error, get_orgnr and the shapes the routes pass
in and answer with. The filing, the revisionsberättelse and the händelser are part 2's (the functions that raise PortStub)."""

from dataclasses import dataclass, field
from typing import Any, Literal, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.companies.org_number import company_org_number
from api.company_lookup.bolagsverket.client import BolagsverketClient
from api.company_lookup.bolagsverket.types import HandelseMeddelande, HandlingTyp, KontrolleraUtfall
from api.integrations.types import ExtensionLogger

_TS = "src/extensions/general/bolagsverket/lib/submission-service.ts"


class BolagsverketSubmissionError(Exception):
  """A refusal carrying its structured error code (api.common.error_registry); extension.py answers it in the canonical envelope."""

  def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
    super().__init__(message)
    self.code = code
    self.message = message
    self.details = details


@dataclass(frozen=True, slots=True)
class Undertecknare:
  """Who signs at Bolagsverket. `roll` is None for the revisor of a revisionsberättelse. SECURITY: `pnr` is a plaintext personnummer."""

  pnr: str = field(repr=False)
  fornamn: str
  efternamn: str
  epost: str
  roll: str | None = None


@dataclass(frozen=True, slots=True)
class SubmitParams:
  """SECURITY: `avsandare_pnr` and `undertecknare.pnr` are plaintext personnummer, needed only for the calls to Bolagsverket. They never
  reach a log or the database."""

  company_id: str
  user_id: str
  fiscal_period_id: str
  annual_report_version_id: str
  # The sender's personnummer (12 digits), which skapa-inlamningtoken requires.
  avsandare_pnr: str = field(repr=False)
  # Who signs the fastställelseintyg.
  undertecknare: Undertecknare
  kvittens_epost: list[str] | None = None
  # Told that a handling was uploaded (API 2.1): the revisor's address when the revisionsberättelse is to follow.
  notifiering_epost: list[str] | None = None
  # The avtalstextAndrad of the avtalstext the user accepted.
  accepted_avtalstext_andrad: str | None = None
  # Upload even when kontrollera answers with warnings (GUIDE 4.2.2).
  ignore_warnings: bool | None = None


@dataclass(frozen=True, slots=True)
class SubmitRevisionsberattelseParams:
  company_id: str
  user_id: str
  fiscal_period_id: str
  # The sender's personnummer (12 digits): whose eget utrymme the file lands in.
  avsandare_pnr: str = field(repr=False)
  # The revisor, who signs the revisionsberättelse at Bolagsverket.
  undertecknare: Undertecknare
  # The revisionsberättelse, iXBRL XHTML in UTF-8, as the revisor delivered it.
  xhtml: str = field(repr=False)
  kvittens_epost: list[str] | None = None
  # Told that the revisionsberättelse was uploaded (e.g. the company's contact).
  notifiering_epost: list[str] | None = None
  accepted_avtalstext_andrad: str | None = None
  ignore_warnings: bool | None = None


# The outcomes are the routes' JSON, so they keep the wire's key names.


class KontrolleraStopped(TypedDict):
  outcome: Literal["kontrollera_stopped"]
  submissionId: str
  utfall: list[KontrolleraUtfall]


class Uploaded(TypedDict):
  outcome: Literal["uploaded"]
  submissionId: str
  handlingTyp: HandlingTyp
  idnummer: str
  sha256: str
  url: str
  utfall: list[KontrolleraUtfall]


class StateUnknown(TypedDict):
  outcome: Literal["state_unknown"]
  submissionId: str
  idnummer: str | None
  url: str | None
  message: str


class AvtalRequired(TypedDict):
  outcome: Literal["avtal_required"]
  avtalstext: str
  avtalstextAndrad: str


class PreflightFailed(TypedDict):
  outcome: Literal["preflight_failed"]
  issues: list[Any]


type UploadOutcome = KontrolleraStopped | Uploaded | StateUnknown
type SubmitResult = AvtalRequired | PreflightFailed | UploadOutcome
type SubmitRevisionsberattelseResult = AvtalRequired | UploadOutcome


@dataclass(frozen=True, slots=True)
class ServiceDeps:
  """`app_url` is the absolute base URL Bolagsverket reaches this API on: the webhook is {app_url}/extensions/ext/bolagsverket/webhook."""

  session: AsyncSession
  client: BolagsverketClient
  app_url: str
  log: ExtensionLogger


@dataclass(frozen=True, slots=True)
class WebhookHandlingResult:
  status: int
  body: dict[str, Any]


async def get_orgnr(session: AsyncSession, company_id: str) -> str:
  """The 10-digit orgnr the API expects (no dash, no century)."""
  org_number = await company_org_number(session, company_id)
  if not org_number:
    raise ValueError("Organisationsnummer saknas i företagsinställningarna.")
  return org_number


async def submit_arsredovisning(deps: ServiceDeps, params: SubmitParams) -> SubmitResult:
  raise PortStub(f"{_TS}:submitArsredovisning")


async def submit_revisionsberattelse(deps: ServiceDeps, params: SubmitRevisionsberattelseParams) -> SubmitRevisionsberattelseResult:
  raise PortStub(f"{_TS}:submitRevisionsberattelse")


async def apply_handelse(session: AsyncSession, message: HandelseMeddelande, company_ids: list[str], log: ExtensionLogger | None = None) -> None:
  raise PortStub(f"{_TS}:applyHandelse")


async def handle_webhook(session: AsyncSession, message: Any, auth_header: str | None, log: ExtensionLogger | None = None) -> WebhookHandlingResult:
  """`message` is the parsed JSON body, whatever it is: the sender is not known to be Bolagsverket until the auth header is checked."""
  raise PortStub(f"{_TS}:handleWebhook")
