"""Port of src/lib/inkorg/__tests__/flag.test.ts (5): the new Inkorg page's rollout and where the inbox lives.
INKORG_V2_COMPANY_IDS is the setting of that name (FORTKNOX_INKORG_V2_COMPANY_IDS)."""

import pytest
from api.documents.inkorg_flag import INKORG_HREF, LEGACY_INBOX_HREF, inbox_href, inkorg_v2_rollout, is_inkorg_v2_enabled
from api.settings import settings


@pytest.fixture
def rollout(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
  monkeypatch.setattr(settings, "INKORG_V2_COMPANY_IDS", "")
  return monkeypatch


class TestIsInkorgV2Enabled:
  def test_is_nobody_when_inkorg_v2_company_ids_is_unset_or_blank(self, rollout: pytest.MonkeyPatch) -> None:
    assert inkorg_v2_rollout() == []
    assert is_inkorg_v2_enabled("co-1") is False
    rollout.setattr(settings, "INKORG_V2_COMPANY_IDS", "   ")
    assert is_inkorg_v2_enabled("co-1") is False

  def test_is_the_listed_companies_each_once_ignoring_blanks_and_spaces(self, rollout: pytest.MonkeyPatch) -> None:
    rollout.setattr(settings, "INKORG_V2_COMPANY_IDS", " co-1, ,co-2 ,co-1")
    assert inkorg_v2_rollout() == ["co-1", "co-2"]
    assert is_inkorg_v2_enabled("co-1") is True
    assert is_inkorg_v2_enabled("co-2") is True
    assert is_inkorg_v2_enabled("co-3") is False

  def test_is_everyone_for_star(self, rollout: pytest.MonkeyPatch) -> None:
    rollout.setattr(settings, "INKORG_V2_COMPANY_IDS", "*")
    assert inkorg_v2_rollout() == "all"
    assert is_inkorg_v2_enabled("anyone") is True

  def test_is_never_on_without_a_company_even_for_star(self, rollout: pytest.MonkeyPatch) -> None:
    rollout.setattr(settings, "INKORG_V2_COMPANY_IDS", "*")
    assert is_inkorg_v2_enabled(None) is False
    assert is_inkorg_v2_enabled("") is False


class TestInboxHref:
  def test_is_the_new_page_in_the_rollout_and_the_workspace_under_inkop_outside_it(self) -> None:
    assert inbox_href(True) == INKORG_HREF == "/inkorg"
    assert inbox_href(False) == LEGACY_INBOX_HREF == "/e/general/invoice-inbox"
