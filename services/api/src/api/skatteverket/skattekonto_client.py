"""Skatteverket's Skattekonto API v2.1.0 (src/extensions/general/skatteverket/lib/skattekonto-client.ts): the saldo and the
transactions of one tax account, 555 days back by default and 915 at most."""

from dataclasses import dataclass
from typing import Any, NoReturn
from urllib.parse import quote

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_json import json_parse
from api.settings import settings
from api.skatteverket.api_client import SkvAuditTarget, SkvAuth, skv_request_with_auth
from api.skatteverket.audit import SkvAuditActor

DEFAULT_SKATTEKONTO_BASE_URL = "https://api.test.skatteverket.se/beskattning/skattekonto/v2"

NO_SKATTEKONTO_MESSAGE = "Inget skattekonto är registrerat hos Skatteverket."

SALDO_ENDPOINT = "skattekonto/saldo"
TRANSAKTIONER_ENDPOINT = "skattekonto/transaktioner"
SKATTEKONTO_AUDIT_ENDPOINTS = (SALDO_ENDPOINT, TRANSAKTIONER_ENDPOINT)
"""The audit labels of the two reads; also the ownership proof's (connection_store.py)."""


def get_skattekonto_base_url() -> str:
  return settings.SKATTEVERKET_SKATTEKONTO_API_BASE_URL or DEFAULT_SKATTEKONTO_BASE_URL


class SkatteverketSkattekontoError(Exception):
  """A skattekonto failure of Skatteverket's own (felkod 1-5), apart from auth, access and throttling."""

  name = "SkatteverketSkattekontoError"

  def __init__(self, message: str, felkod: int | float | None, http_status: int) -> None:
    super().__init__(message)
    self.felkod = felkod
    self.http_status = http_status


_FELKOD_MESSAGES: dict[int | float, str] = {
  1: "Felaktigt organisationsnummer.",
  2: "Felaktigt datum.",
  3: NO_SKATTEKONTO_MESSAGE,
  4: "Internt fel hos Skatteverket. Försök igen om en stund.",
  5: "Skattekontot är stängt.",
}


def _raise_error_response(response: httpx.Response) -> NoReturn:
  try:
    fel = json_parse(response.text)
  except (ValueError, RecursionError):
    fel = None
  felkod = fel.get("felkod") if isinstance(fel, dict) else None
  if isinstance(felkod, int | float) and not isinstance(felkod, bool):
    message = _FELKOD_MESSAGES.get(felkod) or fel.get("felmeddelande") or f"Skatteverket-fel {felkod}"
    raise SkatteverketSkattekontoError(message, felkod, response.status_code)
  if response.status_code == 404:
    # A bare 404 on /skattekonton/{id}: Skatteverket keeps no skattekonto for that identity yet (seen on newly formed
    # companies, whose same request later answers 200).
    raise SkatteverketSkattekontoError(NO_SKATTEKONTO_MESSAGE, None, 404)
  raise SkatteverketSkattekontoError(f"Skatteverket svarade med {response.status_code}", None, response.status_code)


def is_skattekonto_missing(err: object) -> bool:
  """Skatteverket has no skattekonto for the identity: felkod 3, or a bare 404. A state of the account there, not a failed
  request: callers record and show it, they do not log it as an error."""
  return isinstance(err, SkatteverketSkattekontoError) and (err.felkod == 3 or (err.felkod is None and err.http_status == 404))


async def _read(session: AsyncSession, auth: SkvAuth, path: str, endpoint: str, omfragad: str, actor: SkvAuditActor) -> dict[str, Any]:
  audit = SkvAuditTarget(endpoint, actor.company_id, actor.user_id, ag_registrerad_id=omfragad, expect_json=True)
  response = await skv_request_with_auth(session, auth, "GET", path, audit, base_url=get_skattekonto_base_url())
  if not response.is_success:
    _raise_error_response(response)
  data: dict[str, Any] = json_parse(response.text)
  return data


async def get_saldo(session: AsyncSession, auth: SkvAuth, omfragad: str, actor: SkvAuditActor, datum: str | None = None) -> dict[str, Any]:
  """GET /skattekonton/{omfragad}/saldo, as of `datum` (YYYY-MM-DD) when given. `omfragad` is the 12-digit identity."""
  query = f"?datum={quote(datum, safe='')}" if datum else ""
  return await _read(session, auth, f"/skattekonton/{omfragad}/saldo{query}", SALDO_ENDPOINT, omfragad, actor)


@dataclass(frozen=True, slots=True)
class Transaktioner:
  """`listed` is False for a body that carries neither list: the empty lists are then a stand-in, not Skatteverket saying
  the account has no rows, and the sync must not read them as "every upcoming row was withdrawn"."""

  tidigare: list[dict[str, Any]]
  kommande: list[dict[str, Any]]
  listed: bool


async def get_transaktioner(session: AsyncSession, auth: SkvAuth, omfragad: str, datum_from: str | None, actor: SkvAuditActor) -> Transaktioner:
  """GET /skattekonton/{omfragad}/transaktioner."""
  query = f"?datumFrom={quote(datum_from, safe='')}" if datum_from else ""
  data = await _read(session, auth, f"/skattekonton/{omfragad}/transaktioner{query}", TRANSAKTIONER_ENDPOINT, omfragad, actor)
  tidigare, kommande = data.get("tidigareTransaktioner"), data.get("kommandeTransaktioner")
  return Transaktioner(tidigare or [], kommande or [], isinstance(tidigare, list) or isinstance(kommande, list))
