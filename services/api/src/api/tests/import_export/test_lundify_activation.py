"""Port of src/lib/providers/bjornlunden/__tests__/activation.test.ts."""

from urllib.parse import parse_qs, quote, unquote, urlsplit

import pytest
from api.migration_providers.lundify import LUNDIFY_ACTIVATION_BASE_URL, build_lundify_activation_url, get_bjorn_lunden_activation_key
from api.settings import settings

KEY = "11111111-2222-4333-8444-555555555555"
CALLBACK = "https://app.fortknox.example/extensions/ext/arcim-migration/callback"


class TestActivationKey:
  @pytest.mark.parametrize("value", ["", "   "])
  def test_is_none_when_unset_or_blank(self, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setattr(settings, "BJORN_LUNDEN_ACTIVATION_KEY", value)
    assert get_bjorn_lunden_activation_key() is None

  def test_is_trimmed_when_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "BJORN_LUNDEN_ACTIVATION_KEY", f" {KEY} ")
    assert get_bjorn_lunden_activation_key() == KEY


class TestActivationUrl:
  def test_follows_bl_activate_integration_key_encoded_redirect_url_extra_state(self) -> None:
    url = build_lundify_activation_url(KEY, CALLBACK, "state-abc_123")
    assert url == f"{LUNDIFY_ACTIVATION_BASE_URL}/{KEY}/{quote(CALLBACK, safe='')}?extra=state-abc_123"

  def test_encodes_the_redirect_url_as_one_path_segment_so_its_slashes_do_not_split_the_path(self) -> None:
    segments = urlsplit(build_lundify_activation_url(KEY, CALLBACK, "s")).path.strip("/").split("/")
    assert segments == ["activate-integration", KEY, quote(CALLBACK, safe="")]
    assert unquote(segments[2]) == CALLBACK

  def test_percent_encodes_a_state_that_carries_url_significant_characters(self) -> None:
    state = "a+b&c=d/e"
    query = urlsplit(build_lundify_activation_url(KEY, CALLBACK, state)).query
    assert parse_qs(query)["extra"] == [state]
    assert "&c=" not in query
