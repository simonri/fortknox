"""Skatteverket's AGI (arbetsgivardeklaration) client (src/extensions/general/skatteverket/lib/agi-client.ts), over two APIs:
inlamning v1.7.7 (XML ingest and JSON status) and hanteraredovisningsperiod v1.2.8 (period lock and receipts).

Filing: POST /underlag, poll kontrollresultat, skapaGranskningsunderlag for the BankID link, and the kvittenser once signed. Each call
has its own audit label; 'agi/submit' is read by the migration-reset guard and must not change.

A 400/404/409 carries an error envelope, answered as AgiError so a caller can show meddelandeTillAnvandare as it is; the
transport already raises 401/403/429 as SkatteverketAuthError."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_json import js_stringify
from api.settings import settings
from api.skatteverket.api_client import SkvAuditTarget, SkvAuth, skv_request_with_auth
from api.skatteverket.audit import SkvAuditActor

_DEFAULT_HANTERA_BASE_URL = "https://api.test.skatteverket.se/arbetsgivardeklaration/hanteraredovisningsperiod/v1"


@dataclass(frozen=True, slots=True)
class AgiAnswer:
  status: int
  data: Any


@dataclass(frozen=True, slots=True)
class AgiError:
  status: int
  error: str
  body: Any = None


_DEFAULT_INLAMNING_BASE_URL = "https://api.test.skatteverket.se/arbetsgivardeklaration/inlamning/v1"


def _inlamning_base_url() -> str:
  return settings.SKATTEVERKET_AGD_INLAMNING_API_BASE_URL or _DEFAULT_INLAMNING_BASE_URL


def _hantera_base_url() -> str:
  return settings.SKATTEVERKET_AGD_PERIOD_API_BASE_URL or _DEFAULT_HANTERA_BASE_URL


def _period_path(arbetsgivare: str, period: str) -> str:
  return f"/arbetsgivare/{arbetsgivare}/redovisningsperioder/{period}"


def _read_error(response: httpx.Response) -> AgiError:
  try:
    body = response.json()
  except ValueError:
    return AgiError(response.status_code, f"Skatteverket svarade med {response.status_code}")
  if isinstance(body, dict) and isinstance(body.get("meddelandeTillAnvandare"), str):
    return AgiError(response.status_code, body["meddelandeTillAnvandare"], body)
  return AgiError(response.status_code, js_stringify(body))


async def agi_get_kvittenser(session: AsyncSession, auth: SkvAuth, arbetsgivare: str, period: str, actor: SkvAuditActor) -> AgiAnswer | AgiError:
  """GET .../kvittenser: the receipts of a period, each with uuidKvittens, signeradAv and signeradTid. Until the first signing
  Skatteverket answers 404, not an empty list: that is nothing on file yet, so it is the empty list and the audit row
  records a normal answer. `actor` is who the audit row names: the user who asked, or None for a call no user started."""
  audit = SkvAuditTarget(
    endpoint="kvittenser",
    company_id=actor.company_id,
    user_id=actor.user_id,
    ag_registrerad_id=arbetsgivare,
    redovisningsperiod=period,
    ok_statuses=(404,),
  )
  response = await skv_request_with_auth(session, auth, "GET", f"{_period_path(arbetsgivare, period)}/kvittenser", audit, base_url=_hantera_base_url())
  if response.status_code == 404:
    return AgiAnswer(404, {"kvittenser": []})
  if not response.is_success:
    return _read_error(response)
  return AgiAnswer(response.status_code, response.json())


@dataclass(frozen=True, slots=True)
class AgiScope:
  """What a call was about, for its audit row; None where the caller cannot know."""

  arbetsgivare: str | None
  period: str | None


def _text_field(name: str) -> Any:
  def read(body: Any) -> str | None:
    value = body.get(name) if isinstance(body, dict) else None
    return value if isinstance(value, str) else None

  return read


_status_field = _text_field("status")


def _audit(auth: SkvAuth, endpoint: str, scope: AgiScope, **rest: Any) -> SkvAuditTarget:
  return SkvAuditTarget(endpoint, auth.company_id, auth.user_id, ag_registrerad_id=scope.arbetsgivare, redovisningsperiod=scope.period, **rest)


def _read_answer(response: httpx.Response) -> AgiAnswer | AgiError:
  return AgiAnswer(response.status_code, response.json()) if response.is_success else _read_error(response)


async def agi_post_underlag(session: AsyncSession, auth: SkvAuth, xml: str, scope: AgiScope) -> AgiAnswer | AgiError:
  """POST /underlag: the XML; answers {inlamningId}. Skatteverket validates it (415 unparseable, 400 felkod 38 fields missing)."""
  audit = _audit(auth, "agi/submit", scope)
  return _read_answer(
    await skv_request_with_auth(session, auth, "POST", "/underlag", audit, xml, base_url=_inlamning_base_url(), content_type="application/xml")
  )


async def agi_get_kontrollresultat(session: AsyncSession, auth: SkvAuth, inlamning_id: int, scope: AgiScope) -> AgiAnswer | AgiError:
  """GET /underlag/{inlamningId}/kontrollresultat: {status, kontrollrapport?}, to be polled while the status is PROCESSING."""
  audit = _audit(auth, "agi/kontrollresultat", scope, skv_status_of=_status_field)
  return _read_answer(await skv_request_with_auth(session, auth, "GET", f"/underlag/{inlamning_id}/kontrollresultat", audit, base_url=_inlamning_base_url()))


async def agi_skapa_granskningsunderlag(session: AsyncSession, auth: SkvAuth, arbetsgivare: str, period: str) -> AgiAnswer | AgiError:
  """POST .../skapaGranskningsunderlag with the period locked: {link, tillstand, meddelande}, the Mina Sidor link the user signs
  at. A 409 is INCORRECT_DATA in the same shape (with a felrapport link): an answer, not a failure."""
  audit = _audit(auth, "agi/granskningsunderlag", AgiScope(arbetsgivare, period), ok_statuses=(409,), skv_status_of=_text_field("tillstand"))
  path = f"{_period_path(arbetsgivare, period)}/skapaGranskningsunderlag?lasPeriod=true"
  response = await skv_request_with_auth(session, auth, "POST", path, audit, base_url=_inlamning_base_url())
  return AgiAnswer(409, response.json()) if response.status_code == 409 else _read_answer(response)


async def agi_las_upp_period(session: AsyncSession, auth: SkvAuth, arbetsgivare: str, period: str) -> AgiAnswer | AgiError:
  """POST .../lasUpp: release a period locked for signing. An answer without a JSON body is {}."""
  audit = _audit(auth, "agi/lasUpp", AgiScope(arbetsgivare, period))
  response = await skv_request_with_auth(session, auth, "POST", f"{_period_path(arbetsgivare, period)}/lasUpp", audit, base_url=_hantera_base_url())
  if not response.is_success:
    return _read_error(response)
  try:
    return AgiAnswer(response.status_code, response.json())
  except ValueError:
    return AgiAnswer(response.status_code, {})


async def _kontrollera(session: AsyncSession, auth: SkvAuth, uppgift: str, endpoint: str, payload: Mapping[str, Any]) -> AgiAnswer | AgiError:
  audit = _audit(auth, endpoint, AgiScope(_text_field("agRegistreradId")(payload), _text_field("redovisningsPeriod")(payload)), skv_status_of=_status_field)
  return _read_answer(await skv_request_with_auth(session, auth, "POST", f"/underlag/{uppgift}/kontrollera", audit, payload, base_url=_inlamning_base_url()))


async def agi_kontrollera_hu(session: AsyncSession, auth: SkvAuth, hu: Mapping[str, Any]) -> AgiAnswer | AgiError:
  """Validate one huvuduppgift (AGIKontrolleraHUSchema's shape) without saving it: {status, fel}."""
  return await _kontrollera(session, auth, "huvuduppgift", "agi.kontrollera.hu", hu)


async def agi_kontrollera_iu(session: AsyncSession, auth: SkvAuth, iu: Mapping[str, Any]) -> AgiAnswer | AgiError:
  """Validate one individuppgift (AGIKontrolleraIUSchema's shape) without saving it: {status, fel}."""
  return await _kontrollera(session, auth, "individuppgift", "agi.kontrollera.iu", iu)
