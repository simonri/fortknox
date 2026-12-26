"""Port of src/extensions/general/skatteverket/__tests__/api-client-diagnostics.test.ts: what an authentication refusal leaves in the
log after the logger's real redaction."""

import json
from typing import Any

import pytest
import pytest_asyncio
from api.common.logger import create_test_logger
from api.skatteverket import agi_client, api_client, audit
from api.skatteverket.api_client import SYSTEM_AUTH, SkatteverketAuthError, SkvAuth
from api.skatteverket.audit import SkvAuditActor
from api.skatteverket.system_auth import token_provider
from api.tests.skatteverket.transport import Line

pytestmark = pytest.mark.asyncio

EMPLOYER = "165561234567"
RECEIPT_PATH = f"/arbetsgivare/{EMPLOYER}/redovisningsperioder/202609/kvittenser"
PERIOD_API = "arbetsgivardeklaration/hanteraredovisningsperiod/v1"


class Diagnostics:
  def __init__(self, line: Line, records: list[dict[str, Any]]) -> None:
    self.line = line
    self.records = records

  def respond(self, status: int) -> None:
    self.line.answers(status, {"error": "Invalid client id or secret"}, {"WWW-Authenticate": "Client-ID-Enforcement"})

  async def refused_receipts(self, auth: SkvAuth | None = None) -> SkatteverketAuthError:
    auth = auth or self.line.user
    actor = SkvAuditActor(self.line.company_id, auth.user_id or None)
    with pytest.raises(SkatteverketAuthError) as refused:
      await agi_client.agi_get_kvittenser(self.line.session, auth, EMPLOYER, "202609", actor)
    return refused.value

  def logged(self, status: int, *fields: str) -> tuple[Any, ...]:
    [record] = [record for record in self.records if record["msg"] == f"{status} from Skatteverket API"]
    return tuple(record[field] for field in fields)

  @property
  def text(self) -> str:
    return json.dumps(self.records, ensure_ascii=False)


@pytest_asyncio.fixture
async def diagnostics(line: Line, monkeypatch: pytest.MonkeyPatch) -> Diagnostics:
  records: list[Any] = []
  for module, name in ((api_client, "skatteverket-api-client"), (audit, "skatteverket-audit"), (token_provider, "skatteverket-system-auth")):
    monkeypatch.setattr(module, "log", create_test_logger(name, records))
  line.world.configure(SKATTEVERKET_APIGW_CLIENT_ID="private-gateway-id", SKATTEVERKET_APIGW_CLIENT_SECRET="private-gateway-secret")
  await line.store("private-user-bearer", "private-refresh")
  return Diagnostics(line, records)


class TestDiagnosticsAfterRedaction:
  @pytest.mark.parametrize("status", [401, 403])
  @pytest.mark.parametrize("host", ["api.skatteverket.se", "api.test.skatteverket.se"])
  async def test_keeps_the_receipts_actual_destination(self, diagnostics: Diagnostics, status: int, host: str) -> None:
    diagnostics.line.world.configure(SKATTEVERKET_AGD_PERIOD_API_BASE_URL=f"https://{host}/{PERIOD_API}")
    diagnostics.respond(status)
    await diagnostics.refused_receipts()

    fields = diagnostics.logged(status, "url", "requestHost", "apiService", "gatewayRoute", "authMode")
    assert fields == ("[REDACTED]", host, "agd-period", "direct", "user")
    for secret in (EMPLOYER, "private-gateway-id", "private-gateway-secret", "private-user-bearer", "private-refresh"):
      assert secret not in diagnostics.text

  async def test_reports_the_connector_without_inferring_its_upstream(self, diagnostics: Diagnostics) -> None:
    diagnostics.line.world.configure(
      SKATTEVERKET_APIGW_CLIENT_ID="", SKATTEVERKET_OAUTH2_CLIENT_ID="", CONNECTOR_KEY="private-connector-key", CONNECT_URL="https://broker.example"
    )
    diagnostics.respond(401)
    await diagnostics.refused_receipts()

    assert diagnostics.logged(401, "url", "requestHost", "apiService", "gatewayRoute") == ("[REDACTED]", "broker.example", "agd-period", "connector")
    for private in ("private-connector-key", "private-user-bearer", "api.test.skatteverket.se"):
      assert private not in diagnostics.text

  async def test_reports_system_requests_as_direct_when_user_requests_use_the_connector(
    self, diagnostics: Diagnostics, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def system_token() -> str:
      return "private-system-bearer"

    monkeypatch.setattr(api_client, "get_system_access_token", system_token)
    diagnostics.line.world.configure(
      CONNECTOR_KEY="private-connector-key",
      CONNECT_SKV_CANARY_COMPANIES=diagnostics.line.company_id,
      SKATTEVERKET_AGD_PERIOD_API_BASE_URL=f"https://api.skatteverket.se/{PERIOD_API}",
    )
    diagnostics.respond(401)

    assert (await diagnostics.refused_receipts(SYSTEM_AUTH)).code == "SYSTEM_AUTH_FAILED"
    fields = diagnostics.logged(401, "requestHost", "apiService", "gatewayRoute", "authMode")
    assert fields == ("api.skatteverket.se", "agd-period", "direct", "system")
    assert diagnostics.line.headers["Authorization"] == "Bearer private-system-bearer"
    assert "private-system-bearer" not in diagnostics.text

  async def test_an_unmapped_direct_api_does_not_obscure_the_refusal(self, diagnostics: Diagnostics) -> None:
    diagnostics.respond(401)
    refused = await diagnostics.line.refusal(path=RECEIPT_PATH, base_url="https://custom.example/unmapped")
    assert refused.code == "ACCESS_DENIED"
    assert diagnostics.logged(401, "requestHost", "apiService", "gatewayRoute") == ("custom.example", "unknown", "direct")

  @pytest.mark.parametrize("status", [200, 400, 404])
  async def test_leaves_other_answers_unlogged(self, diagnostics: Diagnostics, status: int) -> None:
    diagnostics.respond(status)
    response = await diagnostics.line.request(path=RECEIPT_PATH, base_url=f"https://api.skatteverket.se/{PERIOD_API}")
    assert response.status_code == status
    assert diagnostics.records == []
