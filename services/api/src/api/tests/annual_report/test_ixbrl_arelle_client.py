"""The client of the Arelle validator service (src/lib/bokslut/ixbrl/validate/__tests__/arelle-client.test.ts)."""

import base64
import json
from typing import Any

import httpx
import pytest
from api.annual_report.ixbrl.validate.arelle_client import validate_ixbrl_with_arelle
from api.common import fetch as fetch_module

pytestmark = pytest.mark.asyncio

URL = "https://validator.example/validate"


class Validator:
  """The service: what it answers and the requests it got."""

  def __init__(self) -> None:
    self.answer: Any = {"ok": True, "issues": []}
    self.status = 200
    self.requests: list[Any] = []

  async def fetch(self, url: str, init: Any) -> httpx.Response:
    self.requests.append((url, init["headers"], json.loads(init["body"])))
    return httpx.Response(self.status, json=self.answer)


@pytest.fixture
def validator(monkeypatch: pytest.MonkeyPatch) -> Validator:
  service = Validator()
  monkeypatch.setattr(fetch_module, "fetch", service.fetch)
  return service


async def test_is_unavailable_when_no_validator_is_configured(validator: Validator) -> None:
  result = await validate_ixbrl_with_arelle("<html />", url="")
  assert (result["status"], result["issues"][0]["code"]) == ("unavailable", "ARELLE-NOT-CONFIGURED")
  assert validator.requests == []


async def test_sends_the_exact_artifact_and_accepts_a_clean_validation(validator: Validator) -> None:
  validator.answer = {"ok": True, "validator_version": "2.37.50", "issues": []}
  result = await validate_ixbrl_with_arelle("<html>åäö</html>", url=URL, token="secret")
  assert result == {"status": "passed", "validator_version": "2.37.50", "issues": []}
  [(url, headers, body)] = validator.requests
  assert (url, headers["Authorization"]) == (URL, "Bearer secret")
  assert base64.b64decode(body["content_base64"]).decode() == "<html>åäö</html>"


async def test_names_the_file_it_validates_the_arsredovisning_by_default(validator: Validator) -> None:
  await validate_ixbrl_with_arelle("<html />", url=URL)
  await validate_ixbrl_with_arelle("<html />", url=URL, filename="revisionsberattelse.xhtml")
  assert [body["filename"] for _, _, body in validator.requests] == ["arsredovisning.xhtml", "revisionsberattelse.xhtml"]


async def test_normalizes_errors_into_a_blocking_result(validator: Validator) -> None:
  issue = {"code": "xbrl.5.2.5.2", "severity": "error", "message": "Invalid fact"}
  validator.answer = {"ok": False, "issues": [issue]}
  result = await validate_ixbrl_with_arelle("<html />", url=URL)
  assert (result["status"], result["issues"]) == ("failed", [issue])


async def test_an_issue_of_unknown_severity_blocks_and_a_warning_does_not(validator: Validator) -> None:
  validator.answer = {"issues": [{"severity": "warning", "message": " Se över "}]}
  warned = await validate_ixbrl_with_arelle("<html />", url=URL)
  assert (warned["status"], warned["issues"]) == ("warnings", [{"code": "ARELLE", "severity": "warning", "message": "Se över"}])
  validator.answer = {"issues": [{"severity": "fatal"}]}
  failed = await validate_ixbrl_with_arelle("<html />", url=URL)
  assert (failed["status"], failed["issues"][0]["message"]) == ("failed", "Arelle reported a validation issue.")


async def test_is_unavailable_when_the_service_refuses_or_answers_no_json_object(validator: Validator) -> None:
  validator.answer = []
  assert (await validate_ixbrl_with_arelle("<html />", url=URL))["issues"][0]["code"] == "ARELLE-UNAVAILABLE"
  validator.status = 503
  assert (await validate_ixbrl_with_arelle("<html />", url=URL))["issues"][0]["code"] == "ARELLE-HTTP-503"
