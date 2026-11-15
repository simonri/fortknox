"""The rest of src/lib/utils.ts and lib/support.ts, lib/xml/escape.ts and lib/init.ts as ported by platform.api.06
(their formatters are pinned against Node in tests/parity/platform/test_parity_utils.py; Accounted's utils.test.ts
belongs to chunk auth.api.01)."""

import asyncio

import pytest
from api.common import init
from api.common.analytics.posthog_observability import posthog_sink
from api.common.observability import sink
from api.common.support import get_support_recipient_email
from api.common.utils import TimeoutAfterError, chunk, with_timeout
from api.common.xml import escape_xml
from api.companies import service as companies_service
from api.settings import settings


class TestWithTimeout:
  @pytest.mark.asyncio
  async def test_resolves_with_the_value_when_it_settles_in_time(self) -> None:
    async def quick() -> str:
      return "ok"

    assert await with_timeout(quick(), 1000) == "ok"

  @pytest.mark.asyncio
  async def test_rejects_after_the_deadline_and_lets_the_work_finish(self) -> None:
    finished: list[bool] = []

    async def slow() -> None:
      await asyncio.sleep(0.05)
      finished.append(True)

    with pytest.raises(TimeoutAfterError, match=r"^Timeout after 10ms$"):
      await with_timeout(slow(), 10)
    await asyncio.sleep(0.1)
    assert finished == [True]

  @pytest.mark.asyncio
  async def test_rejects_when_the_work_itself_rejects(self) -> None:
    async def failing() -> None:
      raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
      await with_timeout(failing(), 1000)


def test_chunk_splits_into_consecutive_slices() -> None:
  assert chunk([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]
  assert chunk([], 3) == []


def test_escape_xml_escapes_the_ampersand_first() -> None:
  assert escape_xml("&lt; <a href=\"x\">'</a>") == "&amp;lt; &lt;a href=&quot;x&quot;&gt;&apos;&lt;/a&gt;"


class TestSupportRecipient:
  def test_the_setting_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SUPPORT_RECIPIENT_EMAIL", "help@fortknox.example")
    assert get_support_recipient_email() == "help@fortknox.example"

  def test_falls_back_to_the_branding_support_address(self, monkeypatch: pytest.MonkeyPatch) -> None:
    class Branding:
      support_email = "support@gnubok.se"

    monkeypatch.setattr(settings, "SUPPORT_RECIPIENT_EMAIL", "")
    monkeypatch.setattr(companies_service, "get_branding", lambda: Branding())
    assert get_support_recipient_email() == "support@gnubok.se"


class TestEnsureInitialized:
  def test_registers_the_posthog_sink_only_when_analytics_is_enabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
    sink.reset_observability_sink()
    monkeypatch.setattr(init, "_initialized", False)
    monkeypatch.setattr(init, "is_analytics_enabled", lambda: False)
    init.ensure_initialized()
    assert not sink.is_observability_configured()

    monkeypatch.setattr(init, "_initialized", False)
    monkeypatch.setattr(init, "is_analytics_enabled", lambda: True)
    init.ensure_initialized()
    assert sink.get_observability_sink() is posthog_sink
    sink.reset_observability_sink()
