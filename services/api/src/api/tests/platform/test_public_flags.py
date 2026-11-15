"""Port of src/lib/env/__tests__/public-flags.test.ts (vi.stubEnv becomes the FORTKNOX_SELF_HOSTED setting)."""

import pytest
from api.common.public_flags import flag_enabled, is_self_hosted
from api.settings import settings


class TestFlagEnabled:
  def test_is_true_only_for_the_exact_string_true(self) -> None:
    assert flag_enabled("true") is True
    assert flag_enabled("false") is False
    assert flag_enabled("") is False
    assert flag_enabled(None) is False

  def test_does_not_accept_near_misses_that_would_silently_switch_a_flag_on(self) -> None:
    # An operator typing TRUE/1/yes gets the documented default, not a guess.
    assert flag_enabled("TRUE") is False
    assert flag_enabled("True") is False
    assert flag_enabled("1") is False
    assert flag_enabled("yes") is False
    assert flag_enabled(" true") is False

  def test_treats_an_unsubstituted_docker_sentinel_as_off(self) -> None:
    assert flag_enabled("__NEXT_PUBLIC_SELF_HOSTED__") is False

  def test_reads_the_value_the_entrypoint_substituted(self) -> None:
    assert flag_enabled("true") is True


class TestIsSelfHosted:
  def test_follows_the_setting_at_call_time_not_at_module_load(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SELF_HOSTED", "true")
    assert is_self_hosted() is True
    # Same module, different value: the read is not frozen into a module-level constant.
    monkeypatch.setattr(settings, "SELF_HOSTED", "false")
    assert is_self_hosted() is False

  def test_is_false_when_the_variable_is_absent_hosted_is_the_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SELF_HOSTED", "")
    assert is_self_hosted() is False
