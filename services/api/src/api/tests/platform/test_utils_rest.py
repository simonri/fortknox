"""The rest of src/lib/utils.ts and lib/support.ts, lib/xml/escape.ts and lib/init.ts as ported by platform.api.06
(their formatters are pinned against Node in tests/parity/platform/test_parity_utils.py; Accounted's utils.test.ts
is ported in test_format.py)."""

import asyncio
from typing import Any

import pytest
from api.common import init
from api.common.analytics import ensure_observability
from api.common.logger import create_test_logger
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
    monkeypatch.setattr(ensure_observability, "_ensured", False)
    monkeypatch.setattr(ensure_observability, "is_analytics_enabled", lambda: False)
    init.ensure_initialized()
    assert not sink.is_observability_configured()

    monkeypatch.setattr(init, "_initialized", False)
    monkeypatch.setattr(ensure_observability, "_ensured", False)
    monkeypatch.setattr(ensure_observability, "is_analytics_enabled", lambda: True)
    init.ensure_initialized()
    assert sink.get_observability_sink().name == "posthog"
    sink.reset_observability_sink()

  def test_warns_once_about_missing_extension_variables(self, monkeypatch: pytest.MonkeyPatch) -> None:
    for aliases in init.REQUIRED_EXTENSION_VARS:
      for name in aliases:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "")
    monkeypatch.setenv("FORTKNOX_ENABLE_BANKING_APP_ID", "app")  # the base name meets the _PRODUCTION requirement
    monkeypatch.setenv("FORTKNOX_WHATSAPP_ACCESS_TOKEN", "token")
    records: list[Any] = []
    monkeypatch.setattr(init, "log", create_test_logger("init", records))
    monkeypatch.setattr(init, "_initialized", False)
    monkeypatch.setattr(ensure_observability, "is_analytics_enabled", lambda: False)
    init.ensure_initialized()
    init.ensure_initialized()
    missing = [
      "FORTKNOX_ENABLE_BANKING_PRIVATE_KEY_PRODUCTION or FORTKNOX_ENABLE_BANKING_PRIVATE_KEY",
      "FORTKNOX_OPENROUTER_API_KEY",
      "FORTKNOX_WHATSAPP_PHONE_NUMBER_ID",
      "FORTKNOX_WHATSAPP_APP_SECRET",
      "FORTKNOX_WHATSAPP_VERIFY_TOKEN",
      "FORTKNOX_WHATSAPP_PHONE_HASH_KEY",
      "FORTKNOX_WHATSAPP_PHONE_ENCRYPTION_KEY",
    ]
    message = "Missing extension environment variables (extensions needing them may not work): " + ", ".join(missing)
    assert [(r["level"], r["msg"]) for r in records] == [("warn", message)]

    for aliases in init.REQUIRED_EXTENSION_VARS:
      monkeypatch.setenv(aliases[0], "x")
    assert init.missing_extension_environment() == []
