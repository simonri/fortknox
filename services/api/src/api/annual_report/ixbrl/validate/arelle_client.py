"""Taxonomy validation of exact iXBRL bytes through the configured Arelle service, mandatory before a connected filing
(src/lib/bokslut/ixbrl/validate/arelle-client.ts)."""

import base64
import json
from collections.abc import Mapping
from typing import Any, Literal, TypedDict

from api.common import fetch as fetch_module
from api.common.abort import AbortSignal
from api.common.zod import js_trim
from api.settings import settings

type ArelleSeverity = Literal["error", "warning", "info"]


class ArelleValidationIssue(TypedDict):
  code: str
  severity: ArelleSeverity
  message: str


class ArelleValidationResult(TypedDict):
  status: Literal["passed", "warnings", "failed", "unavailable"]
  validator_version: str | None
  issues: list[ArelleValidationIssue]


def _unavailable(code: str, message: str) -> ArelleValidationResult:
  return {"status": "unavailable", "validator_version": None, "issues": [{"code": code, "severity": "error", "message": message}]}


def _issue(item: Mapping[str, Any]) -> ArelleValidationIssue:
  severity = item.get("severity")
  return {
    "code": js_trim(item.get("code") or "") or "ARELLE",
    "severity": severity if severity in ("warning", "info") else "error",
    "message": js_trim(item.get("message") or "") or "Arelle reported a validation issue.",
  }


async def validate_ixbrl_with_arelle(
  xhtml: str, *, url: str | None = None, token: str | None = None, timeout_ms: int = 60_000, filename: str = "arsredovisning.xhtml"
) -> ArelleValidationResult:
  """`url` and `token` default to the configured service's; `filename` is the name the validator's logs give the document."""
  url = settings.BOLAGSVERKET_ARELLE_VALIDATOR_URL if url is None else url
  token = settings.BOLAGSVERKET_ARELLE_VALIDATOR_TOKEN if token is None else token
  if not url:
    return _unavailable("ARELLE-NOT-CONFIGURED", "Arelle validator service is not configured.")
  try:
    response = await fetch_module.fetch(
      url,
      {
        "method": "POST",
        "headers": {"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})},
        "body": json.dumps({"filename": filename, "content_base64": base64.b64encode(xhtml.encode()).decode()}),
        "signal": AbortSignal.timeout(timeout_ms),
      },
    )
    if not response.is_success:
      await response.aclose()
      return _unavailable(f"ARELLE-HTTP-{response.status_code}", f"Arelle validator returned HTTP {response.status_code}.")
    body = json.loads(await response.aread())
    issues = [_issue(item) for item in body.get("issues") or []]
    failed = body.get("ok") is False or any(issue["severity"] == "error" for issue in issues)
    return {
      "status": "failed" if failed else "warnings" if issues else "passed",
      "validator_version": body.get("validator_version"),
      "issues": issues,
    }
  except Exception as error:
    return _unavailable("ARELLE-UNAVAILABLE", str(error))
