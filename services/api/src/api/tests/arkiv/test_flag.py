"""Port of src/lib/arkiv/__tests__/flag.test.ts."""

import pytest
from api.arkiv.flag import arkiv_brain_rollout, arkiv_section_rollout, is_arkiv_brain_enabled, is_arkiv_section_enabled
from api.settings import settings


class TestSection:
  def test_is_nobody_when_unset_the_listed_companies_otherwise_everyone_for_a_star(self, monkeypatch: pytest.MonkeyPatch) -> None:
    assert arkiv_section_rollout() == []
    assert not is_arkiv_section_enabled("co-1")
    monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", " co-1, ,co-2 ,co-1")
    assert arkiv_section_rollout() == ["co-1", "co-2"]
    assert is_arkiv_section_enabled("co-1")
    assert not is_arkiv_section_enabled("co-3")
    assert not is_arkiv_section_enabled(None)
    monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", "*")
    assert arkiv_section_rollout() == "all"
    assert is_arkiv_section_enabled("anyone")
    assert not is_arkiv_section_enabled(None)

  def test_does_not_open_the_brain(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", "co-1")
    assert not is_arkiv_brain_enabled("co-1")


class TestBrainRollout:
  def test_is_nobody_when_unset_everyone_for_a_star_and_the_listed_ids_otherwise(self, monkeypatch: pytest.MonkeyPatch) -> None:
    assert arkiv_brain_rollout() == []
    for value, rollout in (("*", "all"), (" co-1, ,co-2 ", ["co-1", "co-2"]), ("co-1,co-2,co-1", ["co-1", "co-2"])):
      monkeypatch.setattr(settings, "ARKIV_BRAIN_COMPANY_IDS", value)
      assert arkiv_brain_rollout() == rollout

  def test_does_not_read_the_section_flag(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", "co-1")
    assert arkiv_brain_rollout() == []
    assert not is_arkiv_brain_enabled("co-1")


class TestBrain:
  def test_is_off_for_everyone_when_unset(self) -> None:
    assert not is_arkiv_brain_enabled("co-1")

  def test_lists_companies_tolerates_spaces_and_a_star_means_everyone(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ARKIV_BRAIN_COMPANY_IDS", " co-1, co-2 ")
    assert is_arkiv_brain_enabled("co-1")
    assert not is_arkiv_brain_enabled("co-3")
    assert not is_arkiv_brain_enabled(None)
    monkeypatch.setattr(settings, "ARKIV_BRAIN_COMPANY_IDS", "*")
    assert is_arkiv_brain_enabled("anyone")
