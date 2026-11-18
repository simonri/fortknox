"""SCB:s allmänna företagsregister, the free API (SokPaVar layout Je); port of src/lib/parties/scb/config.ts, ported
early by parties.api.01.

Access is a client certificate SCB issues per user plus its password; both live in env vars only, never in settings
rows or the repository. Accounted's names were SCB_API_CERT_PFX_BASE64, SCB_API_CERT_PASSWORD and SCB_API_BASE_URL;
Fortknox reads them with its env prefix (FORTKNOX_SCB_API_CERT_PFX_BASE64, ...), as every other setting.
"""

import base64
from collections.abc import Mapping
from dataclasses import dataclass

from api.settings import settings

SCB_DEFAULT_BASE_URL = "https://privateapi.scb.se/nv0101/v1/sokpavar"


@dataclass(frozen=True, slots=True)
class ScbConfig:
  base_url: str
  pfx: bytes
  passphrase: str
  timeout_ms: int


def _env() -> dict[str, str]:
  return {
    "SCB_API_CERT_PFX_BASE64": settings.SCB_API_CERT_PFX_BASE64,
    "SCB_API_CERT_PASSWORD": settings.SCB_API_CERT_PASSWORD,
    "SCB_API_BASE_URL": settings.SCB_API_BASE_URL,
  }


def is_scb_configured(env: Mapping[str, str] | None = None) -> bool:
  """True when the hosted environment carries SCB credentials: gates the button."""
  e = _env() if env is None else env
  return bool(e.get("SCB_API_CERT_PFX_BASE64") and e.get("SCB_API_CERT_PASSWORD"))


def scb_config_from_env(env: Mapping[str, str] | None = None) -> ScbConfig:
  e = _env() if env is None else env
  pfx = e.get("SCB_API_CERT_PFX_BASE64")
  passphrase = e.get("SCB_API_CERT_PASSWORD")
  if not pfx or not passphrase:
    raise RuntimeError("SCB är inte konfigurerat: SCB_API_CERT_PFX_BASE64 och SCB_API_CERT_PASSWORD saknas.")
  # `env.SCB_API_BASE_URL ?? default`: an unset variable is the default (an empty setting reads as unset).
  base = e.get("SCB_API_BASE_URL") or SCB_DEFAULT_BASE_URL
  # Buffer.from(s, 'base64') skips characters outside the alphabet instead of failing.
  return ScbConfig(base_url=base.rstrip("/"), pfx=base64.b64decode(pfx + "===", validate=False), passphrase=passphrase, timeout_ms=20_000)
