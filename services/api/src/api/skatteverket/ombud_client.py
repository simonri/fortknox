"""Client for Skatteverket's "Ombudshantering via API" v2, scope `obr`
(src/extensions/general/skatteverket/lib/ombud-client.ts; Tjänstebeskrivning v2.0, 2022-06-16).

Every call runs on the SYSTEM identity: the point is to ask the register about grants that name the platform's org number
as the ombud. Both list operations answer a bare JSON array (an enveloped one is accepted). Content-Type goes on the GETs
too: the register answers 400 without it."""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal
from urllib.parse import quote, urlencode

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import add_days_iso, today_iso_stockholm
from api.common.js_json import json_parse
from api.common.logger import create_logger
from api.common.whatwg_url import url_hostname, url_protocol
from api.settings import settings
from api.skatteverket.api_client import (
  SYSTEM_AUTH,
  SkatteverketAuthError,
  SkvAudit,
  SkvAuditTarget,
  SkvUnauditedRegisterCall,
  get_skatteverket_environment,
  skv_request_with_auth,
)
from api.skatteverket.audit import SkvAuditActor
from api.skatteverket.connection_store import SkvBehorighet

log = create_logger("skatteverket-ombud-client")

OMBUD_API_TEST_BASE_URL = "https://api.test.skatteverket.se/behorighet/ombudshantering/v2"
OMBUD_API_PROD_BASE_URL = "https://api.skatteverket.se/behorighet/ombudshantering/v2"

OMBUD_COMPANY_GUIDE_URL = "https://www.skatteverket.se/foretag/drivaforetag/ombudforettforetag/utseombudforettforetag.4.5a85666214dbad743ff1158c.html"
"""The fallback beside the deep link: Skatteverket's guide for a company. Not skatteverket.se/ombud, which reads as if the
ombud were for the person signing."""

OMBUD_DEEP_LINK_VALIDITY_WEEKS = 3


def get_ombud_api_base_url() -> str:
  if settings.SKATTEVERKET_OMBUD_API_BASE_URL:
    return settings.SKATTEVERKET_OMBUD_API_BASE_URL.rstrip("/")
  return OMBUD_API_PROD_BASE_URL if get_skatteverket_environment() == "prod" else OMBUD_API_TEST_BASE_URL


OMBUD_ROLE_KEYS: tuple[SkvBehorighet, ...] = ("lasombud", "moms_ombud")
"""The behörigheter companies are asked for, keyed as the connection row stores them."""

OMBUD_ROLES: dict[SkvBehorighet, dict[str, str]] = {
  # "Skattekonto, bara läsbehörighet".
  "lasombud": {"code": "skol", "env": "SKATTEVERKET_OMBUD_ROLL_LASOMBUD"},
  # "Momsdeklaration, ombud"; not the broader "Momsdeklaration, deklarationsombud".
  "moms_ombud": {"code": "momsdeklaration_ombud", "env": "SKATTEVERKET_OMBUD_ROLL_MOMS"},
}
"""The register role (rollbeteckning) behind each behörighet, read from GET /roller in the test service on 2026-11-03.
Matching is on the code alone; the setting overrides a code, should production differ."""


def get_ombud_role_code(key: SkvBehorighet) -> str:
  role = OMBUD_ROLES[key]
  override: str = getattr(settings, role["env"]).strip()
  return override or role["code"]


def classify_ombud_role(roll: str) -> SkvBehorighet | None:
  """Which of the asked-for behörigheter a register role is; None for some other role (companies hand out many)."""
  return next((key for key in OMBUD_ROLE_KEYS if roll == get_ombud_role_code(key)), None)


@dataclass(frozen=True, slots=True)
class Behorighetspost:
  huvudman: str
  roll: str
  giltig_from: str
  giltig_tom: str | None = None
  rollbeskrivning: str | None = None


def is_allowed_deep_link_url(raw: str) -> bool:
  """The settings page sends the browser here, so the register's answer is not trusted blindly: https on skatteverket.se or
  a subdomain only."""
  # The browser's own parsing: urlsplit reads the host of https://evil.example\.skatteverket.se differently.
  host = url_hostname(raw) or ""
  return url_protocol(raw) == "https:" and (host == "skatteverket.se" or host.endswith(".skatteverket.se"))


type OmbudApiErrorCode = Literal[
  # 403 for the system identity: scope or avtal missing, not a company-level fact.
  "OBR_FORBIDDEN",
  "OBR_BAD_RESPONSE",
  "OBR_HTTP_ERROR",
]


class OmbudApiError(Exception):
  name = "OmbudApiError"

  def __init__(self, message: str, code: OmbudApiErrorCode, status: int | None = None) -> None:
    super().__init__(message)
    self.code: OmbudApiErrorCode = code
    self.status = status


def _unwrap_list(value: Any, candidate_keys: Sequence[str], operation: str) -> list[Any]:
  if isinstance(value, list):
    return value
  if isinstance(value, dict):
    for key in candidate_keys:
      if isinstance(value.get(key), list):
        log.info("ombud list envelope observed", {"operation": operation, "key": key})
        found: list[Any] = value[key]
        return found
  raise OmbudApiError(f"Oväntat svarsformat från Ombudshantering ({operation}).", "OBR_BAD_RESPONSE")


type OmbudCaller = SkvAuditActor | Literal["ombud_register"]
"""Whose register call this is. A company's own is audited against it; 'ombud_register' marks the platform's own calls as
ombud, which the transport logs instead, since the audit table is per company."""


def _ombud_audit(caller: OmbudCaller, endpoint: str, huvudman: str | None = None) -> SkvAudit:
  if caller == "ombud_register":
    return SkvUnauditedRegisterCall(endpoint)
  assert isinstance(caller, SkvAuditActor)
  # Every register call reads its answer as JSON, so a 2xx without it is an error and must not be recorded 'ok'.
  return SkvAuditTarget(endpoint, caller.company_id, caller.user_id, ag_registrerad_id=huvudman, expect_json=True)


async def _ombud_request(session: AsyncSession, method: Literal["GET", "POST"], path: str, audit: SkvAudit, body: Any = None) -> httpx.Response:
  try:
    return await skv_request_with_auth(
      session, SYSTEM_AUTH, method, path, audit, body, base_url=get_ombud_api_base_url(), accept="application/json", content_type="application/json"
    )
  except SkatteverketAuthError as err:
    # A 403 on a read service is "this company did not grant us"; on the register itself it means the platform may not call
    # the service at all, which must never be recorded as a company's grant state.
    if err.code == "OMBUD_GRANT_MISSING":
      raise OmbudApiError("Ombudshantering-tjänsten nekade anropet: kontrollera att scopet obr och avtalet är på plats.", "OBR_FORBIDDEN", 403) from err
    raise


def _read_json(response: httpx.Response, operation: str) -> Any:
  if response.is_success:
    try:
      return json_parse(response.text)
    except (ValueError, RecursionError) as e:
      raise OmbudApiError(f"Ombudshantering svarade utan JSON ({operation}).", "OBR_BAD_RESPONSE", response.status_code) from e
  excerpt = f": {response.text[:200]}" if response.text else ""
  raise OmbudApiError(f"Ombudshantering svarade {response.status_code} ({operation}){excerpt}", "OBR_HTTP_ERROR", response.status_code)


def _build_query(params: Mapping[str, str | None]) -> str:
  given = {key: value for key, value in params.items() if value}
  return f"?{urlencode(given)}" if given else ""


def _parse_post(row: Any) -> Behorighetspost:
  bad = OmbudApiError("Behörighetsposter från Ombudshantering kunde inte tolkas.", "OBR_BAD_RESPONSE")
  if not isinstance(row, dict):
    raise bad
  required = [row.get(key) for key in ("huvudman", "roll", "giltigFrom")]
  optional = [row.get(key) for key in ("rollbeskrivning", "ombud", "giltigTom")]
  if not all(isinstance(v, str) for v in required) or not all(v is None or isinstance(v, str) for v in optional):
    raise bad
  return Behorighetspost(row["huvudman"], row["roll"], row["giltigFrom"], row.get("giltigTom"), row.get("rollbeskrivning"))


async def list_ombud_grants(session: AsyncSession, caller: OmbudCaller, *, huvudman: str | None = None, empty_on_404: bool = False) -> list[Behorighetspost]:
  """GET /ombud/autentisieratOmbud: every behörighetspost where the platform is the ombud, for one 12-digit huvudman or all.
  Current and FUTURE grants; use is_grant_active before trusting one.

  A 404 is "wrong URI", yet it cannot be told from an empty register. By default it raises, so a single-company probe falls
  back instead of recording a denial on a transport fault; only the sync cron passes `empty_on_404`, with its
  empty-register guard."""
  operation = "ombud/autentisieratOmbud"
  path = f"/ombud/autentisieratOmbud{_build_query({'huvudman': huvudman})}"
  response = await _ombud_request(session, "GET", path, _ombud_audit(caller, operation, huvudman))
  if response.status_code == 404 and empty_on_404:
    return []
  rows = _unwrap_list(_read_json(response, operation), ["behorighetsposter", "Behorighetsposter", "behorigheter"], operation)
  return [_parse_post(row) for row in rows]


async def get_ombud_role_descriptions(session: AsyncSession, roll: str | None = None) -> list[dict[str, Any]]:
  """GET /roller: the rollbeteckningar with descriptions. Diagnostics only: the codes asked for are in OMBUD_ROLES."""
  response = await _ombud_request(session, "GET", f"/roller{_build_query({'roll': roll})}", _ombud_audit("ombud_register", "roller"))
  rows = _unwrap_list(_read_json(response, "roller"), ["rollbeskrivningsposter", "Rollbeskrivningsposter", "roller"], "roller")
  if not all(isinstance(r, dict) and isinstance(r.get("roll"), str) and isinstance(r.get("rollbeskrivning"), str | None) for r in rows):
    raise OmbudApiError("Rollbeskrivningar från Ombudshantering kunde inte tolkas.", "OBR_BAD_RESPONSE")
  return rows


@dataclass(frozen=True, slots=True)
class UtseOmbudDeepLink:
  """`roller`: the codes the link pre-selects, by behörighet. `expires_on`: yyyy-mm-dd, three weeks from creation."""

  djuplank: str
  roller: dict[SkvBehorighet, str]
  expires_on: str


async def create_utse_ombud_deep_link(
  session: AsyncSession,
  huvudman: str,
  actor: SkvAuditActor,
  keys: Sequence[SkvBehorighet] = OMBUD_ROLE_KEYS,
  giltig_tom: str | None = None,
  now: datetime | None = None,
) -> UtseOmbudDeepLink:
  """A link the company opens to appoint the platform as ombud with the given roles pre-selected, then signs with BankID."""
  roller = {key: get_ombud_role_code(key) for key in keys}
  response = await _ombud_request(
    session,
    "POST",
    f"/ombud/autentisieratOmbud/huvudman/{quote(huvudman, safe='')}/djuplank/utseombud",
    _ombud_audit(actor, "system-connection/deeplink", huvudman),
    {"ombudsroller": list(roller.values()), **({"giltigTom": giltig_tom} if giltig_tom else {})},
  )
  body = _read_json(response, "djuplank/utseombud")
  djuplank = body.get("djuplank") if isinstance(body, dict) else None
  if not isinstance(djuplank, str) or not is_allowed_deep_link_url(djuplank):
    log.warn("deep link rejected", {"issues": ["djuplank must be an https skatteverket.se URL"]})
    raise OmbudApiError("Djuplänken från Ombudshantering kunde inte tolkas.", "OBR_BAD_RESPONSE")
  # Shown to the user as a date: counted from the Swedish calendar day.
  return UtseOmbudDeepLink(djuplank, roller, add_days_iso(today_iso_stockholm(now), OMBUD_DEEP_LINK_VALIDITY_WEEKS * 7))


# ── Pure helpers over behörighetsposter ───────────────────────────────────────────────────────────────────────────


def is_grant_active(post: Behorighetspost, today: str) -> bool:
  """giltigFrom is today or earlier and giltigTom is empty (tillsvidare) or today or later; yyyy-mm-dd compares as text."""
  if not post.giltig_from or post.giltig_from > today:
    return False
  return not (post.giltig_tom and post.giltig_tom < today)


def normalize_huvudman(raw: str) -> str | None:
  """Register identities arrive as 12 digits, sometimes with a separator: 12 digits or None."""
  digits = re.sub(r"[^0-9]", "", raw)
  return digits if len(digits) == 12 else None


@dataclass(slots=True)
class HuvudmanGrantSummary:
  """`roles`: every rollbeteckning seen, active or not. `recognized` False with roles means the register lists roles we cannot
  name: a wrong role code, not a company decision. `signed_from`: per behörighet the latest giltigFrom among its ACTIVE
  posts, None when none is active; read through grant_counts_for, never on its own."""

  huvudman: str
  roles: list[str] = field(default_factory=list)
  recognized: bool = False
  signed_from: dict[SkvBehorighet, str | None] = field(default_factory=lambda: {"lasombud": None, "moms_ombud": None})

  def active(self, key: SkvBehorighet) -> bool:
    return self.signed_from[key] is not None


def summarize_grants(posts: Iterable[Behorighetspost], today: str) -> dict[str, HuvudmanGrantSummary]:
  """One row per huvudman saying which of the two behörigheter are active today. Other roles are kept in `roles` for the
  probe detail but decide nothing."""
  out: dict[str, HuvudmanGrantSummary] = {}
  for post in posts:
    huvudman = normalize_huvudman(post.huvudman)
    if huvudman is None:
      log.warn("behorighetspost with unparsable huvudman skipped", {"huvudman": post.huvudman, "roll": post.roll})
      continue
    row = out.setdefault(huvudman, HuvudmanGrantSummary(huvudman))
    if post.roll not in row.roles:
      row.roles.append(post.roll)
    key = classify_ombud_role(post.roll)
    if key is None:
      continue
    row.recognized = True
    if is_grant_active(post, today):
      row.signed_from[key] = max(row.signed_from[key] or "", post.giltig_from[:10])
  return out


@dataclass(frozen=True, slots=True)
class OmbudGrantClaim:
  """A company's claim on its org number, as Swedish days. `opt_in_day`: its connection row was created for this number.
  `proven_on`: per behörighet the latest day a current member read that behörighet's data for the number with their own
  BankID for this company (find_companies_with_ownership_proof), None for none."""

  opt_in_day: str
  proven_on: Mapping[SkvBehorighet, str | None]


OMBUD_PROOF_WINDOW_DAYS = 30
"""How long before its opt-in a company's BankID proof still speaks for it."""


def grant_counts_for(summary: HuvudmanGrantSummary | None, key: SkvBehorighet, claim: OmbudGrantClaim) -> bool:
  """Whether a register grant counts for a company's claim (product decisions 2026-10-02 and 2026-11-13).

  Org numbers are public and any tenant can type one, so a grant signed BEFORE the opt-in may have been given for someone
  else's use of the number and is not inherited on the number alone. One signed on or after the opt-in was signed by a
  firmatecknare for this very connection. An earlier one counts when the company proved with BankID that it may see that
  behörighet's own data, on or after the grant was signed and at most OMBUD_PROOF_WINDOW_DAYS before its opt-in: asking it
  to sign again is a dead end, since Skatteverket refuses to sign a grant that already stands (crm#1762)."""
  signed = summary.signed_from[key] if summary else None
  if not signed:
    return False
  if signed >= claim.opt_in_day:
    return True
  proof = claim.proven_on[key]
  return proof is not None and proof >= signed and proof >= add_days_iso(claim.opt_in_day, -OMBUD_PROOF_WINDOW_DAYS)


def grant_predates_opt_in(summary: HuvudmanGrantSummary | None, key: SkvBehorighet, claim: OmbudGrantClaim) -> bool:
  """The behörighet is active at Skatteverket but does not count: signed before the opt-in, with no BankID proof."""
  return summary is not None and summary.active(key) and not grant_counts_for(summary, key, claim)
