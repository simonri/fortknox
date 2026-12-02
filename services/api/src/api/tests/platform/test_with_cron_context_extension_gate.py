"""Port of src/lib/api/__tests__/with-cron-context-extension-gate.test.ts: with_cron_context's `require_extension`.

A cron that runs an integration is skipped, before its body, when this installation does not run the integration: a
skip, not an outage. Accounted answered it 200 {skipped, reason, processed}; a Fortknox cron is a Dramatiq actor (PLAN
4.5), so the run returns that summary instead. The gate arrives with lib/api/with-cron-context.ts at the pin
(platform.delta.03): those cases are behind_pin until then.

No counterpart: the CRON_SECRET check before the gate, and withServiceCronContext's gate before its Supabase
configuration check (an actor has no request to authenticate and no service-role client to build).
"""

from typing import Any

import pytest
from api.common.cron_context import CronContext, with_cron_context
from api.integrations.registry import extension_registry
from api.tests.port_manifest import behind_pin

CRON_CONTEXT_AT_PIN = behind_pin("files", "src/lib/api/with-cron-context.ts", "the require_extension gate")


class Registry:
  def __init__(self) -> None:
    self.calls: list[str] = []
    self.enabled = True

  def get(self, extension_id: str) -> Any:
    self.calls.append(extension_id)
    return {"id": extension_id} if self.enabled else None


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Registry:
  r = Registry()
  monkeypatch.setattr(extension_registry, "get", r.get)
  return r


class TestWithCronContextExtensionGate:
  @CRON_CONTEXT_AT_PIN
  @pytest.mark.asyncio
  async def test_skips_the_run_when_the_extension_is_not_enabled_before_the_handler_runs(self, registry: Registry) -> None:
    registry.enabled = False
    ran: list[CronContext] = []

    async def handler(ctx: CronContext) -> Any:
      ran.append(ctx)

    result = await with_cron_context("cron.test", require_extension="shopify")(handler)()  # type: ignore[call-arg]
    assert result == {"skipped": True, "reason": "extension_disabled", "processed": 0}
    assert registry.calls == ["shopify"]
    assert ran == []

  @CRON_CONTEXT_AT_PIN
  @pytest.mark.asyncio
  async def test_runs_the_handler_when_the_extension_is_enabled(self, registry: Registry) -> None:
    async def handler(ctx: CronContext) -> Any:
      return {"ran": True}

    assert await with_cron_context("cron.test", require_extension="shopify")(handler)() == {"ran": True}  # type: ignore[call-arg]
    assert registry.calls == ["shopify"]

  @pytest.mark.asyncio
  async def test_leaves_a_cron_without_require_extension_ungated(self, registry: Registry) -> None:
    async def handler(ctx: CronContext) -> Any:
      return {"ran": True}

    assert await with_cron_context("cron.test")(handler)() == {"ran": True}
    assert registry.calls == []
