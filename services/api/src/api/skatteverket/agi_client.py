"""Skatteverket's AGI (arbetsgivardeklaration) client (src/extensions/general/skatteverket/lib/agi-client.ts): the kvittenser read
of the hanteraredovisningsperiod API (v1.2.8). The filing calls come with skatteverket.api.03.

A 400/404/409 carries an error envelope, answered as AgiError so a caller can show meddelandeTillAnvandare as it is; the
transport already raises 401/403/429 as SkatteverketAuthError."""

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
