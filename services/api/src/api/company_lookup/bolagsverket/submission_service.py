"""Filing an årsredovisning at Bolagsverket (src/extensions/general/bolagsverket/lib/submission-service.ts).

The flow (GUIDE 4.2 and 5.3): skapa-inlamningtoken, the avtalstext gate, kontrollera, inlämning till eget utrymme, händelseprenumeration.
The undertecknare then signs the fastställelseintyg with e-legitimation AT Bolagsverket, never in the app. Webhooks and polling drive the
status from there: uploaded, inkommen, (förelagd and komplettering, any number of times), registrerad or avslutad.

Accounted's writes were requests of their own, durable at once. Here the request's transaction is committed before the calls that reach
Bolagsverket's side of the filing and after the upload, so a request that dies in between leaves a row that blocks a second filing.

Personnummer are used for the calls to Bolagsverket and stored nowhere."""

import base64
import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, TypedDict, cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import DbResult, db_message
from api.annual_report import repository as annual_report_repository
from api.annual_report.ixbrl.certificate_role import certificate_role
from api.annual_report.ixbrl.document.generate import generate_ixbrl_document
from api.annual_report.ixbrl.document.layout import embed_kontrollsumma
from api.annual_report.ixbrl.entry_points import K3_AB_RISBS_2021_10_31
from api.annual_report.ixbrl.k3_release import k3_ixbrl_enabled
from api.annual_report.ixbrl.validate.arelle_client import ArelleValidationResult, validate_ixbrl_with_arelle
from api.annual_report.ixbrl.validate.rules import run_preflight_checks
from api.annual_report.version_ixbrl import overlay_faststallelseintyg, overlay_revisorspateckning, overlay_version_signatures
from api.annual_report.version_service import AnnualReportVersion, get_annual_report_version
from api.bookkeeping.document_service import upload_document
from api.closing.rows import column_values
from api.common.dates import today_iso_stockholm
from api.common.js_error import error_message, js_slice, js_str, truthy
from api.common.zod import compile_js_regex, js_trim
from api.companies.org_number import company_org_number
from api.company_lookup.bolagsverket.client import BolagsverketClient
from api.company_lookup.bolagsverket.types import MAX_HANDLING_BYTES, HandelseMeddelande, HandlingTyp, KontrolleraUtfall, SubmissionStatus
from api.company_lookup.repository import BolagsverketRepository, shared_subscription_secret, subscriptions_of_orgnr
from api.events.bus import event_bus
from api.events.types import ArsredovisningForelagd, ArsredovisningRegistered, ArsredovisningStatusChanged, ArsredovisningUploaded, event
from api.integrations.types import ExtensionLogger
from api.models.closing import AnnualReportValidationRun, ArsredovisningSubmission
from api.models.company_lookup import BolagsverketAvtalAcceptance, BolagsverketSubscription

ACTIVE_SUBMISSION_STATUSES: tuple[SubmissionStatus, ...] = ("sending", "uploaded", "unknown", "inkommen", "forelagd", "komplettering")
"""Bolagsverket holds, or may hold, an open filing for the period."""

ARSREDOVISNING_HANDLING_TYPES: tuple[HandlingTyp, ...] = ("arsredovisning_komplett", "arsredovisning_kompletteras")
"""The two an årsredovisning goes up as (API 2.1, Handling.typ)."""

_SIGNATURE_COLUMNS = (
  "signer_name",
  "role",
  "signed_at",
  "status",
  "signing_method",
  "evidence_reference",
  "pateckning_opinion",
  "pateckning_firm_name",
)
_RETRYABLE_STATUSES = frozenset({"draft", "kontrollerad", "error"})
_ABSOLUTE_URL = re.compile(r"https?://")
_ORGNR = re.compile(r"[0-9]{10}")
_HTML = compile_js_regex(r"<html[\s>]", ignore_case=True)
_IX_HEADER = compile_js_regex(r"<ix:header[\s>]", ignore_case=True)
# xbrl.taxonomier.se/se/fr/ar/<rapport>/<version>/<entry>.xsd, the rapport e.g. rar or rarc.
_AUDIT_REPORT_SCHEMA = compile_js_regex(
  r'<link:schemaRef[^>]*xlink:href="https?://xbrl\.taxonomier\.se/se/fr/ar/[a-z]+/(\d{4}-\d{2}-\d{2})/([a-z0-9-]+)\.xsd"', ignore_case=True
)

_STATUS_OF_ARENDE: dict[str, SubmissionStatus] = {
  "arsred_inkommen": "inkommen",
  "arsred_forelaggande_skickat": "forelagd",
  "arsred_komplettering_inkommen": "komplettering",
  "arsred_registrerad": "registrerad",
  "arsred_avslutad_ej_registrerad": "avslutad",
}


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


def hash_pnr(company_id: str, pnr: str, secret: str) -> str:
  """A keyed, non-enumerable reference to a personnummer, for an integration that must correlate one. The filing keeps none."""
  return hmac.new(secret.encode(), f"{company_id}:{re.sub(r'[^0-9]', '', pnr)}".encode(), hashlib.sha256).hexdigest()


def arsredovisning_handling_typ(ixbrl: Any) -> HandlingTyp:
  """Which handling the årsredovisning goes up as: komplett when no revisionsberättelse is needed, kompletteras when one follows as its own
  file. The revisor writes that file, so it is never inside the årsredovisning's: a company with a revisionsberättelse, required or by a
  revisor in the roster, always files kompletteras."""
  pateckning = ixbrl.get("revisorspateckning")
  return "arsredovisning_kompletteras" if pateckning and (pateckning["required"] or pateckning["revisorer"]) else "arsredovisning_komplett"


def _sha256(value: str) -> str:
  return hashlib.sha256(value.encode()).hexdigest()


def _iso(at: datetime) -> str:
  return at.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _checked(result: DbResult, failure: str) -> DbResult:
  if result.error is not None:
    raise RuntimeError(f"{failure}: {db_message(result.error)}")
  return result


async def _avtal_gate(
  repository: BolagsverketRepository, user_id: str, accepted_avtalstext_andrad: str | None, avtalstext: str, avtalstext_andrad: str
) -> AvtalRequired | None:
  """The user must have accepted THIS version of the avtalstext for THIS company before kontrollera or an inlämning may run (GUIDE 4.2).
  The text to show while they have not, None when the call may go on."""
  read = _checked(await repository.avtal_acceptance(user_id, avtalstext_andrad), "Kunde inte kontrollera avtalsgodkännandet")
  if read.first is not None:
    return None
  if accepted_avtalstext_andrad != avtalstext_andrad:
    return {"outcome": "avtal_required", "avtalstext": avtalstext, "avtalstextAndrad": avtalstext_andrad}
  acceptance = BolagsverketAvtalAcceptance(company_id=repository.company_id, user_id=UUID(user_id), avtalstext_andrad=avtalstext_andrad)
  _checked(await repository.insert(acceptance), "Kunde inte spara avtalsgodkännandet")
  return None


async def _refuse_open_submission(repository: BolagsverketRepository, fiscal_period_id: str, handling_types: tuple[HandlingTyp, ...], what: str) -> None:
  """A handling Bolagsverket still holds would be filed (and archived) a second time by a retry. A draft, a stopped or failed attempt and a
  closed case do not block."""
  read = await repository.latest_submission(fiscal_period_id, handling_types=handling_types, statuses=ACTIVE_SUBMISSION_STATUSES)
  active = _checked(read, "Kunde inte kontrollera tidigare inlämningar").first
  if active:
    raise BolagsverketSubmissionError(
      "BOLAGSVERKET_SUBMISSION_EXISTS",
      f"An active {what} ({active['status']}) already exists for this fiscal period.",
      {"submission_id": str(active["id"]), "status": active["status"]},
    )


# ── The årsredovisning ────────────────────────────────────────────────────────────────────────────────────────────


async def _filable_version(deps: ServiceDeps, params: SubmitParams) -> AnnualReportVersion:
  version = await get_annual_report_version(deps.session, UUID(params.company_id), UUID(params.fiscal_period_id), UUID(params.annual_report_version_id))
  if version is None:
    raise BolagsverketSubmissionError("BOLAGSVERKET_VERSION_NOT_FOUND", "The annual report version does not exist for this company and period.")
  summary = version.summary
  if summary["status"] != "signed" or not version.ixbrl_data:
    raise BolagsverketSubmissionError(
      "BOLAGSVERKET_VERSION_NOT_SIGNED",
      "The annual report version must be signed and contain iXBRL before submission.",
      {"annual_report_version_id": summary["id"], "status": summary["status"]},
    )
  if version.validation_summary.get("digital_filing_eligible") is not True:
    raise BolagsverketSubmissionError(
      "BOLAGSVERKET_DIGITAL_INELIGIBLE",
      "The immutable annual report version is not eligible for connected filing.",
      {"issues": version.validation_summary.get("digital_issues") or []},
    )
  # The K3 flag is a kill switch: a K3 version locked while it was on is not filed once it is off.
  if summary["entry_point"] == K3_AB_RISBS_2021_10_31.id and not k3_ixbrl_enabled():
    raise BolagsverketSubmissionError(
      "BOLAGSVERKET_K3_FILING_CLOSED",
      "Connected filing of K3 annual reports is switched off (FORTKNOX_K3_IXBRL_ENABLED).",
      {"annual_report_version_id": summary["id"]},
    )
  return version


def _signer_text(value: str) -> str:
  return re.sub(r"\s+", " ", js_trim(value)).lower()


async def _signed_input(deps: ServiceDeps, params: SubmitParams, ixbrl: dict[str, Any]) -> dict[str, Any]:
  """The locked version's input with its signatures, which are stored apart from the content, and what was recorded after the lock."""
  company_id, fiscal_period_id, version_id = UUID(params.company_id), UUID(params.fiscal_period_id), UUID(params.annual_report_version_id)
  slots = await annual_report_repository.version_signatures(deps.session, company_id, fiscal_period_id, version_id)
  signatures = [column_values(slot, _SIGNATURE_COLUMNS) for slot in slots]
  # Every slot, the revisor's included, must carry evidence: the version is signed only when all are (the trigger
  # complete_annual_report_version_signing).
  if not signatures or any(row["status"] != "signed" or not (row["signed_at"] and row["signing_method"] and row["evidence_reference"]) for row in signatures):
    raise BolagsverketSubmissionError(
      "BOLAGSVERKET_SIGNATURE_EVIDENCE_INCOMPLETE",
      "Every required signer must have version-bound signature evidence.",
      {"annual_report_version_id": params.annual_report_version_id},
    )
  overlay_version_signatures(ixbrl, signatures, complete=True)
  # The roles compare in the taxonomy's words: the filing form offers the roles Bolagsverket accepts, the locked roster may say
  # Styrelseordförande or VD for the same capacity.
  intyg, signer = ixbrl["faststallelseintyg"], params.undertecknare
  locked = (intyg["signer_first_name"], intyg["signer_last_name"], certificate_role(intyg["signer_role"]))
  named = (signer.fornamn, signer.efternamn, certificate_role(signer.roll or ""))
  if [_signer_text(value) for value in locked] != [_signer_text(value) for value in named]:
    raise BolagsverketSubmissionError(
      "BOLAGSVERKET_CERTIFICATE_SIGNER_MISMATCH",
      "The certificate signer must match the signer locked into the annual report version.",
      {"annual_report_version_id": params.annual_report_version_id},
    )
  await overlay_faststallelseintyg(deps.session, company_id, fiscal_period_id, ixbrl, today_iso_stockholm())
  # The revisorspåteckning (ABL 9 kap. 28 §) is given after the board signed.
  await overlay_revisorspateckning(deps.session, company_id, fiscal_period_id, ixbrl, signatures)
  return ixbrl


async def _with_kontrollsumma(deps: ServiceDeps, params: SubmitParams, orgnr: str, xhtml: str) -> tuple[str, str | None]:
  """The document with Bolagsverket's checksum in its <head>, so the kvittens mail carries one that can be verified (TA 4.5, recommended).
  It goes up without one when that fails."""
  try:
    token = await deps.client.create_checksum_token(params.avsandare_pnr, orgnr)
    checksum = await deps.client.create_checksum(token["token"], _base64(xhtml))
    return embed_kontrollsumma(xhtml, checksum["kontrollsumma"], checksum["algoritm"]), checksum["kontrollsumma"]
  except Exception as error:
    deps.log.warn(
      "kontrollsumma generation failed: continuing without embedded checksum",
      {"companyId": params.company_id, "fiscalPeriodId": params.fiscal_period_id, "error": error_message(error)},
    )
    return xhtml, None


async def _record_run(
  repository: BolagsverketRepository, params: SubmitParams | SubmitRevisionsberattelseParams, version_id: UUID, failure: str, **run: Any
) -> None:
  row = AnnualReportValidationRun(
    company_id=repository.company_id, fiscal_period_id=UUID(params.fiscal_period_id), version_id=version_id, user_id=UUID(params.user_id), **run
  )
  _checked(await repository.insert(row), failure)


def _arelle_run(arelle: ArelleValidationResult, artifact_hash: str) -> dict[str, Any]:
  return {
    "validation_layer": "arelle",
    "status": arelle["status"],
    "validator_version": arelle["validator_version"],
    "artifact_hash": artifact_hash,
    "issues": arelle["issues"],
  }


async def submit_arsredovisning(deps: ServiceDeps, params: SubmitParams) -> SubmitResult:
  repository = BolagsverketRepository(deps.session, params.company_id)
  orgnr = await get_orgnr(deps.session, params.company_id)
  version = await _filable_version(deps, params)
  await _refuse_open_submission(repository, params.fiscal_period_id, ARSREDOVISNING_HANDLING_TYPES, "submission")

  # The token also carries the avtalstext to gate on.
  token = await deps.client.create_inlamning_token(params.avsandare_pnr, orgnr)
  avtal = await _avtal_gate(repository, params.user_id, params.accepted_avtalstext_andrad, token["avtalstext"], token["avtalstextAndrad"])
  if avtal is not None:
    return avtal

  ixbrl: Any = await _signed_input(deps, params, version.ixbrl_data or {})
  preflight = run_preflight_checks(ixbrl)
  if not preflight["ok"]:
    return {"outcome": "preflight_failed", "issues": preflight["issues"]}
  xhtml, kontrollsumma = await _with_kontrollsumma(deps, params, orgnr, generate_ixbrl_document(ixbrl)["xhtml"])

  # The final bytes are validated, checksum included: the recorded hash must name the XHTML that is archived and uploaded, or the
  # evidence cannot prove what was filed.
  artifact_hash, version_id = _sha256(xhtml), UUID(params.annual_report_version_id)
  await _record_run(
    repository,
    params,
    version_id,
    "Kunde inte spara lokal validering",
    validation_layer="local",
    status="passed",
    validator_version="accounted-preflight-1",
    artifact_hash=artifact_hash,
    issues=preflight["issues"],
  )
  arelle = await validate_ixbrl_with_arelle(xhtml)
  await _record_run(repository, params, version_id, "Kunde inte spara Arelle-validering", **_arelle_run(arelle, artifact_hash))
  if arelle["status"] == "unavailable":
    raise BolagsverketSubmissionError(
      "BOLAGSVERKET_ARELLE_UNAVAILABLE", "Arelle validation is unavailable. Connected filing is blocked.", {"issues": arelle["issues"]}
    )
  if arelle["status"] == "failed":
    raise BolagsverketSubmissionError("BOLAGSVERKET_ARELLE_FAILED", "Arelle found blocking taxonomy validation errors.", {"issues": arelle["issues"]})

  handling_typ = arsredovisning_handling_typ(ixbrl)
  return await _file_handling(
    deps,
    repository,
    params,
    orgnr,
    _Handling(
      annual_report_version_id=version_id,
      # Unchanged from before kompletteras existed, so the retry of an older attempt still finds its row.
      request_key_seed=f"{params.company_id}:{params.annual_report_version_id}:{deps.client.environment}:{handling_typ}",
      typ=handling_typ,
      taxonomy_version=version.summary["taxonomy_version"],
      entry_point=ixbrl["entry_point_id"],
      xhtml=xhtml,
      document_name=f"arsredovisning-{ixbrl['period']['end']}-inlamnad.xhtml",
      token=token["token"],
      kontrollsumma=kontrollsumma,
    ),
  )


# ── The revisionsberättelse ───────────────────────────────────────────────────────────────────────────────────────


def inspect_revisionsberattelse(xhtml: str) -> tuple[str, str]:
  """The entry point and taxonomy version of a revisionsberättelse. Anything but an XHTML within the size limit whose ix:header references a
  revisionsberättelse taxonomy is refused."""
  size = len(xhtml.encode())
  schema = _AUDIT_REPORT_SCHEMA.search(xhtml)
  if size == 0 or size >= MAX_HANDLING_BYTES or not _HTML.search(xhtml) or not _IX_HEADER.search(xhtml) or schema is None:
    raise BolagsverketSubmissionError(
      "BOLAGSVERKET_RB_INVALID_FILE", "The file is not an iXBRL audit report referencing the Bolagsverket audit report taxonomy.", {"bytes": size}
    )
  return schema.group(2), schema.group(1)


async def submit_revisionsberattelse(deps: ServiceDeps, params: SubmitRevisionsberattelseParams) -> SubmitRevisionsberattelseResult:
  """The revisionsberättelse as its own handling, after the årsredovisning went up kompletteras. The file is the revisor's: their software
  writes it against Bolagsverket's revisionsberättelse taxonomy, and the revisor signs it at Bolagsverket (`undertecknare`). Its content is
  the revisor's responsibility, so the app's own preflight rules do not apply. Its exact bytes are validated with Arelle, archived and
  uploaded as the årsredovisning's are."""
  repository = BolagsverketRepository(deps.session, params.company_id)
  entry_point, taxonomy_version = inspect_revisionsberattelse(params.xhtml)
  orgnr = await get_orgnr(deps.session, params.company_id)

  # The årsredovisning it completes, still open with Bolagsverket (an uncertain upload is reconciled first).
  read = await repository.latest_submission(
    params.fiscal_period_id,
    handling_types=["arsredovisning_kompletteras"],
    statuses=["uploaded", "inkommen", "forelagd", "komplettering"],
    environment=deps.client.environment,
  )
  arsredovisning = _checked(read, "Kunde inte läsa årsredovisningens inlämning").first
  if arsredovisning is None:
    raise BolagsverketSubmissionError(
      "BOLAGSVERKET_RB_NO_ARSREDOVISNING", "No annual report uploaded as arsredovisning_kompletteras is open for this fiscal period."
    )
  await _refuse_open_submission(repository, params.fiscal_period_id, ("revisionsberattelse",), "audit report submission")

  # The run is kept with the årsredovisning version the file completes, under the file's own hash.
  file_hash, version_id = _sha256(params.xhtml), arsredovisning["annual_report_version_id"]
  arelle = await validate_ixbrl_with_arelle(params.xhtml, filename="revisionsberattelse.xhtml")
  if version_id:
    await _record_run(repository, params, version_id, "Kunde inte spara Arelle-validering", **_arelle_run(arelle, file_hash))
  if arelle["status"] == "unavailable":
    raise BolagsverketSubmissionError(
      "BOLAGSVERKET_ARELLE_UNAVAILABLE", "Arelle validation is unavailable. Filing the audit report is blocked.", {"issues": arelle["issues"]}
    )
  if arelle["status"] == "failed":
    raise BolagsverketSubmissionError(
      "BOLAGSVERKET_RB_ARELLE_FAILED", "Arelle found blocking taxonomy validation errors in the audit report.", {"issues": arelle["issues"]}
    )

  token = await deps.client.create_inlamning_token(params.avsandare_pnr, orgnr)
  avtal = await _avtal_gate(repository, params.user_id, params.accepted_avtalstext_andrad, token["avtalstext"], token["avtalstextAndrad"])
  if avtal is not None:
    return avtal
  period = (await repository.period_end(params.fiscal_period_id)).first
  if period is None:
    raise RuntimeError("Räkenskapsåret hittades inte.")

  return await _file_handling(
    deps,
    repository,
    params,
    orgnr,
    _Handling(
      annual_report_version_id=version_id,
      request_key_seed=f"{params.company_id}:{params.fiscal_period_id}:{deps.client.environment}:revisionsberattelse:{file_hash}",
      typ="revisionsberattelse",
      taxonomy_version=taxonomy_version,
      entry_point=entry_point,
      xhtml=params.xhtml,
      document_name=f"revisionsberattelse-{period['period_end'].isoformat()}-inlamnad.xhtml",
      token=token["token"],
      kontrollsumma=None,
    ),
  )


# ── The upload, shared by both ────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _Handling:
  annual_report_version_id: UUID | None
  # Hashed into request_key: one row per identical attempt.
  request_key_seed: str
  typ: HandlingTyp
  taxonomy_version: str | None
  entry_point: str
  xhtml: str = field(repr=False)
  document_name: str
  token: str = field(repr=False)
  kontrollsumma: str | None


def _base64(xhtml: str) -> str:
  return base64.b64encode(xhtml.encode()).decode()


async def _file_handling(
  deps: ServiceDeps, repository: BolagsverketRepository, params: SubmitParams | SubmitRevisionsberattelseParams, orgnr: str, handling: _Handling
) -> UploadOutcome:
  submission_id = await _open_attempt(deps, repository, params, handling)
  # What of the attempt has reached Bolagsverket decides how a failure is recorded: `error` may be retried, `unknown` may not.
  upload = _Upload(deps, repository, params, handling, submission_id)
  try:
    result = await upload.run()
  except Exception as error:
    status = "unknown" if upload.remote_started else "error"
    marked = await repository.update_submission(submission_id, status=status, error_message=js_slice(error_message(error), 2_000))
    if marked.error is not None:
      deps.log.error("could not mark submission as error", {"submissionId": str(submission_id), "dbError": db_message(marked.error)})  # noqa: TRY400 (the TS log line)
    raise
  if result["outcome"] == "uploaded":
    await _after_upload(deps, params, orgnr, result)
  return result


async def _open_attempt(
  deps: ServiceDeps, repository: BolagsverketRepository, params: SubmitParams | SubmitRevisionsberattelseParams, handling: _Handling
) -> UUID:
  """The attempt's row, stored before anything is sent. A stopped kontrollera or a failure before the upload is taken up again on its own
  row: "continue despite warnings" does not become a second filing of the same content."""
  request_key = _sha256(handling.request_key_seed)
  read = await repository.submission_by_request_key(deps.client.environment, request_key)
  existing = _checked(read, "Kunde inte kontrollera inlämningens idempotensnyckel").first
  values: dict[str, Any] = {
    "user_id": UUID(params.user_id),
    "fiscal_period_id": UUID(params.fiscal_period_id),
    "annual_report_version_id": handling.annual_report_version_id,
    "request_key": request_key,
    "handling_typ": handling.typ,
    "taxonomy_version": handling.taxonomy_version,
    "entry_point": handling.entry_point,
    "environment": deps.client.environment,
    "status": "draft",
    "undertecknare_namn": f"{params.undertecknare.fornamn} {params.undertecknare.efternamn}",
    "undertecknare_epost": params.undertecknare.epost,
    "undertecknare_pnr_hash": None,
    "avsandare_pnr_hash": None,
    "kontrollsumma": handling.kontrollsumma,
    "error_message": None,
  }
  submission_id: UUID
  if existing is None:
    created = await repository.insert(ArsredovisningSubmission(company_id=repository.company_id, **values))
    submission_id = _checked(created, "Kunde inte spara inlämningsförsöket").rows[0]["id"]
  else:
    submission_id = existing["id"]
    if existing["status"] not in _RETRYABLE_STATUSES:
      raise BolagsverketSubmissionError(
        "BOLAGSVERKET_SUBMISSION_EXISTS",
        "This exact document already has a submission attempt.",
        {"submission_id": str(submission_id), "status": existing["status"]},
      )
    _checked(await repository.update_submission(submission_id, **values), "Kunde inte återuppta inlämningsförsöket")
  await deps.session.commit()
  return submission_id


@dataclass(slots=True)
class _Upload:
  """One attempt: kontrollera, archive the exact bytes, upload them to eget utrymme, record the receipt."""

  deps: ServiceDeps
  repository: BolagsverketRepository
  params: SubmitParams | SubmitRevisionsberattelseParams
  handling: _Handling
  submission_id: UUID
  remote_started: bool = False

  async def run(self) -> UploadOutcome:
    file_base64 = _base64(self.handling.xhtml)
    svar = await self.deps.client.kontrollera(self.handling.token, file_base64, self.handling.typ)
    utfall = svar.get("utfall") or []
    await self._update("Kunde inte spara Bolagsverkets kontrollresultat", status="kontrollerad", kontrollera_utfall=utfall)
    blocking = any((item.get("typ") or "").lower() == "error" for item in utfall)
    if utfall and (blocking or not self.params.ignore_warnings):
      return {"outcome": "kontrollera_stopped", "submissionId": str(self.submission_id), "utfall": utfall}

    document_id = await self._archive()
    await self._update("Kunde inte låsa inlämningsförsöket före uppladdning", status="sending", upload_started_at=datetime.now(UTC))
    await self.deps.session.commit()
    self.remote_started = True
    return await self._send(file_base64, document_id, utfall)

  async def _update(self, failure: str, **values: Any) -> None:
    _checked(await self.repository.update_submission(self.submission_id, **values), failure)

  async def _archive(self) -> UUID:
    """The exact bytes that go up are räkenskapsinformation (7 years) and are stored before they do."""
    file = {"name": self.handling.document_name, "buffer": self.handling.xhtml.encode(), "type": "application/xhtml+xml"}
    try:
      document = await upload_document(self.deps.session, self.params.user_id, self.params.company_id, file, {"upload_source": "system"})
    except Exception as error:
      message = error_message(error)
      await self.repository.update_submission(self.submission_id, archive_status="failed", error_message=js_slice(message, 2_000))
      raise RuntimeError(f"Dokumentarkivering misslyckades: {message}") from error
    document_id = UUID(document["id"])
    await self._update("Kunde inte koppla det arkiverade dokumentet", dokument_id=document_id, archive_status="stored")
    return document_id

  def _unknown(self, message: str, *, idnummer: str | None = None, url: str | None = None) -> StateUnknown:
    return {"outcome": "state_unknown", "submissionId": str(self.submission_id), "idnummer": idnummer, "url": url, "message": message}

  async def _send(self, file_base64: str, document_id: UUID, utfall: list[KontrolleraUtfall]) -> UploadOutcome:
    log, signer = self.deps.log, self.params.undertecknare
    try:
      svar = await self.deps.client.lamna_in(
        self.handling.token,
        undertecknare=signer.pnr,
        epostadresser=[signer.epost],
        kvittensepostadresser=self.params.kvittens_epost,
        notifiering_epostadresser=self.params.notifiering_epost,
        file_base64=file_base64,
        typ=self.handling.typ,
      )
    except Exception as error:
      message = error_message(error)
      await self.repository.update_submission(self.submission_id, status="unknown", error_message=js_slice(message, 2_000))
      log.error(  # noqa: TRY400 (the TS log line)
        "Bolagsverket upload outcome is unknown: retry blocked",
        {"submissionId": str(self.submission_id), "companyId": self.params.company_id, "error": message},
      )
      return self._unknown("Bolagsverkets mottagande kunde inte bekräftas. Försök inte igen innan status har stämts av.")

    info, url, uploaded_at = svar["handlingsinfo"], svar["url"], datetime.now(UTC)
    idnummer, sha256 = info["idnummer"], info["sha256checksumma"]
    receipt = {
      "idnummer": idnummer,
      "sha256_checksumma": sha256,
      "bolagsverket_url": url,
      "dokument_id": document_id,
      "external_receipt": {"idnummer": idnummer, "sha256_checksumma": sha256, "url": url, "received_at": _iso(uploaded_at)},
      "uploaded_at": uploaded_at,
    }
    stored = await self.repository.update_submission(self.submission_id, status="uploaded", **receipt)
    if stored.error is not None:
      reason = db_message(stored.error)
      log.error(
        "failed to persist uploaded state after successful inlämning: marking unknown",
        {"submissionId": str(self.submission_id), "idnummer": idnummer, "dbError": reason},
      )
      recovered = await self.repository.update_submission(
        self.submission_id,
        status="unknown",
        error_message=js_slice(f"Uppladdningen lyckades men lokal status kunde inte bekräftas: {reason}", 2_000),
        **receipt,
      )
      if recovered.error is not None:
        log.error(
          "could not persist unknown state after successful remote upload",
          {"submissionId": str(self.submission_id), "dbError": db_message(recovered.error)},
        )
      return self._unknown("Bolagsverket tog emot dokumentet men Fortknox kunde inte bekräfta lokal status. Skicka inte igen.", idnummer=idnummer, url=url)
    await self._mark_version_filed()
    await self.deps.session.commit()
    return {
      "outcome": "uploaded",
      "submissionId": str(self.submission_id),
      "handlingTyp": self.handling.typ,
      "idnummer": idnummer,
      "sha256": sha256,
      "url": url,
      "utfall": utfall,
    }

  async def _mark_version_filed(self) -> None:
    """The revisionsberättelse only completes the årsredovisning, whose version is filed already."""
    version_id = self.handling.annual_report_version_id
    if self.handling.typ == "revisionsberattelse" or version_id is None:
      return
    moved = await self.repository.move_version(version_id, from_status="signed", to_status="filed")
    if moved.error is not None:
      self.deps.log.error(
        "failed to mark annual report version as filed",
        {"submissionId": str(self.submission_id), "annualReportVersionId": str(version_id), "dbError": db_message(moved.error)},
      )


async def _after_upload(deps: ServiceDeps, params: SubmitParams | SubmitRevisionsberattelseParams, orgnr: str, result: Uploaded) -> None:
  await event_bus.emit(
    event(
      ArsredovisningUploaded(
        submission_id=result["submissionId"],
        fiscal_period_id=params.fiscal_period_id,
        idnummer=result["idnummer"],
        environment=deps.client.environment,
        user_id=params.user_id,
        company_id=params.company_id,
      )
    ),
    session=deps.session,
  )
  try:
    await ensure_subscription(deps, params.company_id, params.user_id, orgnr)
  except Exception as error:
    # Polling (hamta-handelser) covers the webhooks that then never come.
    deps.log.warn(
      "handelseprenumeration could not be created/renewed: relying on polling fallback",
      {"submissionId": result["submissionId"], "companyId": params.company_id, "error": error_message(error)},
    )


# ── Händelser ─────────────────────────────────────────────────────────────────────────────────────────────────────


def _in_six_months(at: datetime) -> datetime:
  """Date.setMonth(+6): a day the month does not have runs over into the next."""
  years, month = divmod(at.month + 5, 12)
  return at.replace(year=at.year + years, month=month + 1, day=1) + timedelta(days=at.day - 1)


async def ensure_subscription(deps: ServiceDeps, company_id: str, user_id: str, orgnr: str) -> None:
  """Subscribe to the company's händelser, or give the subscription 6 more months (GUIDE 4.3). `auth_secret` authenticates Bolagsverket's
  deliveries: it is made here and no route takes or shows one."""
  if not _ABSOLUTE_URL.match(deps.app_url):
    # A relative or empty address would register a broken endpoint at Bolagsverket.
    raise RuntimeError("FORTKNOX_API_BASE_URL saknas eller är inte en absolut URL: kan inte registrera webhook hos Bolagsverket.")
  repository, environment = BolagsverketRepository(deps.session, company_id), deps.client.environment
  url = f"{deps.app_url.removesuffix('/')}/extensions/ext/bolagsverket/webhook"
  existing = await repository.subscription(orgnr, url, environment)
  # Two companies may have the same orgnr, and Bolagsverket keeps one subscription per (url, orgnr): a new secret would replace the one the
  # other company's deliveries are checked against, so everyone who shares the orgnr shares the secret.
  secret = existing["auth_secret"] if existing else await shared_subscription_secret(deps.session, orgnr, url, environment) or secrets.token_urlsafe(24)
  await deps.client.create_subscription(url, orgnr, secret)
  now = datetime.now(UTC)
  if existing:
    await repository.update_subscription(existing["id"], subscribed_at=now, expires_at=_in_six_months(now))
    return
  await repository.insert(
    BolagsverketSubscription(
      company_id=repository.company_id,
      user_id=UUID(user_id),
      orgnr=orgnr,
      url=url,
      auth_secret=secret,
      environment=environment,
      expires_at=_in_six_months(now),
    )
  )


async def apply_handelse(session: AsyncSession, message: HandelseMeddelande, company_ids: list[str], log: ExtensionLogger | None = None) -> None:
  """Move the submissions one händelsemeddelande concerns, whether it came by webhook or by polling.

  An ärende covers the årsredovisning and, when that was filed kompletteras, the separate revisionsberättelse: every handling the message
  names by idnummer moves. The version and the registered and förelagd events follow the årsredovisning only, so a case with two handlings
  notifies once."""
  arende_status: Any = message["data"].get("status") if isinstance(message["data"], dict) else None
  status = _STATUS_OF_ARENDE.get(arende_status) if isinstance(arende_status, str) else None
  if status is None:
    return  # `test`, or a status the app does not know yet.
  idnummer = [
    js_str(info.get("idnummer")) for info in message["data"].get("handlingsinfo") or [] if info.get("handling") in ("arsredovisning", "revisionsberattelse")
  ]
  for company_id in company_ids:
    repository = BolagsverketRepository(session, company_id)
    submissions = await repository.submissions_of_message(
      idnummer,
      fallback_types=ARSREDOVISNING_HANDLING_TYPES,
      fallback_statuses=["unknown", "uploaded", "inkommen", "forelagd", "komplettering"],
    )
    for submission in submissions:
      if submission["status"] != status:
        await _move_submission(repository, submission, status, arende_status, log)


async def _move_submission(
  repository: BolagsverketRepository, submission: dict[str, Any], status: SubmissionStatus, arende_status: str, log: ExtensionLogger | None
) -> None:
  registered = {"registered_at": datetime.now(UTC)} if status == "registrerad" else {}
  moved = await repository.update_submission(submission["id"], status=status, **registered)
  if moved.error is not None:
    # The status machine refused it. A status that differs from Bolagsverket's must be possible to investigate.
    if log is not None:
      log.warn(
        "handelse rejected: submission status not updated",
        {
          "submissionId": str(submission["id"]),
          "companyId": str(repository.company_id),
          "fromStatus": submission["status"],
          "toStatus": status,
          "bolagsverketStatus": arende_status,
          "dbError": db_message(moved.error),
        },
      )
    return

  case = {
    "submission_id": str(submission["id"]),
    "fiscal_period_id": str(submission["fiscal_period_id"]),
    "user_id": submission["user_id"],
    "company_id": submission["company_id"],
  }
  changed = ArsredovisningStatusChanged(**case, previous_status=submission["status"], status=status, bolagsverket_status=arende_status)
  await event_bus.emit(event(changed), session=repository.session)
  if submission["handling_typ"] == "revisionsberattelse":
    return
  if status == "registrerad":
    await _mark_version_registered(repository, submission, log)
    await event_bus.emit(event(ArsredovisningRegistered(**case)), session=repository.session)
  if status == "forelagd":
    await event_bus.emit(event(ArsredovisningForelagd(**case)), session=repository.session)


async def _mark_version_registered(repository: BolagsverketRepository, submission: dict[str, Any], log: ExtensionLogger | None) -> None:
  version_id = submission["annual_report_version_id"]
  if version_id is None:
    return
  moved = await repository.move_version(version_id, from_status="filed", to_status="registered")
  if moved.error is not None and log is not None:
    log.warn(
      "registered submission did not update annual report version",
      {"submissionId": str(submission["id"]), "versionId": str(version_id), "dbError": db_message(moved.error)},
    )


def _secret_matches(expected: str, provided: str) -> bool:
  return hmac.compare_digest(hashlib.sha256(expected.encode()).digest(), hashlib.sha256(provided.encode()).digest())


async def handle_webhook(session: AsyncSession, message: Any, auth_header: str | None, log: ExtensionLogger | None = None) -> WebhookHandlingResult:
  """`message` is the parsed JSON body, whatever it is: the sender is not known to be Bolagsverket until the auth header matches a secret
  registered for exactly the orgnr the message names (GUIDE 5.4.5.2). Its status is not trusted after that either: _STATUS_OF_ARENDE lists
  the ones that apply, and the database's status machine refuses an illegal move."""
  if not isinstance(message, dict) or not truthy(message.get("data")):
    return WebhookHandlingResult(400, {"ok": False, "reason": "malformed"})
  orgnr = js_str(message.get("id")) if message.get("id") is not None else ""
  if not _ORGNR.fullmatch(orgnr):
    return WebhookHandlingResult(400, {"ok": False, "reason": "malformed orgnr"})
  subscriptions = await subscriptions_of_orgnr(session, orgnr)
  matching = [row for row in subscriptions if auth_header is not None and _secret_matches(row["auth_secret"], auth_header)]
  if not matching:
    return WebhookHandlingResult(401, {"ok": False, "reason": "unknown subscription or bad auth"})
  data = message["data"]
  # The message Bolagsverket sends to test a new subscription.
  if (isinstance(data, dict) and data.get("status") == "test") or message.get("nr") == -1:
    return WebhookHandlingResult(200, {"ok": True})
  await apply_handelse(session, cast("HandelseMeddelande", message), list(dict.fromkeys(str(row["company_id"]) for row in matching)), log)
  return WebhookHandlingResult(200, {"ok": True})
