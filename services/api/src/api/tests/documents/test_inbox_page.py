"""Port of src/lib/inkorg/__tests__/inbox-page.test.ts (19, the two it.each of 16 as parametrized tests): which page is
a company's inbox. hasCapability and getExtensionDefinition are faked as the TS mocked them; INKORG_V2_COMPANY_IDS is
the setting of that name."""

import itertools
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qsl, urlsplit

import pytest
from api.documents import inbox_page
from api.documents.inbox_page import (
  InboxPageReads,
  NotNewInboxReason,
  company_inbox_reads,
  inbox_is_new_page,
  inkorg_href_from_workspace_query,
  is_inbox_workspace,
  why_not_new_inbox,
)
from api.settings import settings

SESSION: Any = object()

# Every combination of the four things the rule reads.
EVERY_CASE = [{"in_rollout": r, "extension_exists": e, "sandbox_locked": s, "has_capability": c} for r, e, s, c in itertools.product((True, False), repeat=4)]


def _id(facts: dict[str, bool]) -> str:
  return "rollout {in_rollout}, extension {extension_exists}, sandbox lock {sandbox_locked}, capability {has_capability}".format(**facts)


def reads_of(facts: dict[str, bool]) -> tuple[InboxPageReads, MagicMock, AsyncMock]:
  sandbox_locked = MagicMock(return_value=facts["sandbox_locked"])
  has_capability = AsyncMock(return_value=facts["has_capability"])
  reads = InboxPageReads(
    in_rollout=facts["in_rollout"], extension_exists=facts["extension_exists"], sandbox_locked=sandbox_locked, has_capability=has_capability
  )
  return reads, sandbox_locked, has_capability


def expected(facts: dict[str, bool]) -> NotNewInboxReason | None:
  """The answer written out by hand, check by check, to hold the rule against."""
  if not facts["in_rollout"]:
    return "outside_rollout"
  if not facts["extension_exists"]:
    return "no_extension"
  if facts["sandbox_locked"]:
    return "sandbox_lock"
  if not facts["has_capability"]:
    return "no_capability"
  return None


@pytest.fixture
def mocks(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  definition = MagicMock(return_value={"sector": "general", "slug": "invoice-inbox"})
  capability = AsyncMock(return_value=True)
  monkeypatch.setattr(inbox_page, "get_extension_definition", definition)
  monkeypatch.setattr(inbox_page, "has_capability", capability)
  monkeypatch.setattr(settings, "INKORG_V2_COMPANY_IDS", "")
  return {"definition": definition, "capability": capability, "env": monkeypatch}


class TestWhyNotNewInbox:
  def test_covers_all_sixteen_cases(self) -> None:
    assert len(EVERY_CASE) == 16
    assert len({tuple(c.items()) for c in EVERY_CASE}) == 16

  @pytest.mark.parametrize("facts", EVERY_CASE, ids=_id)
  @pytest.mark.asyncio
  async def test_each_case(self, facts: dict[str, bool]) -> None:
    reads, _, _ = reads_of(facts)
    assert await why_not_new_inbox(reads) == expected(facts)
    assert await inbox_is_new_page(reads) == (expected(facts) is None)

  @pytest.mark.asyncio
  async def test_is_the_new_page_in_exactly_one_case(self) -> None:
    yes = [facts for facts in EVERY_CASE if await inbox_is_new_page(reads_of(facts)[0])]
    assert yes == [{"in_rollout": True, "extension_exists": True, "sandbox_locked": False, "has_capability": True}]

  @pytest.mark.asyncio
  async def test_reads_nothing_for_a_company_outside_the_rollout_or_an_installation_without_the_extension(self) -> None:
    for facts in [c for c in EVERY_CASE if not c["in_rollout"] or not c["extension_exists"]]:
      reads, sandbox_locked, has_capability = reads_of(facts)
      await why_not_new_inbox(reads)
      sandbox_locked.assert_not_called()
      has_capability.assert_not_called()

  @pytest.mark.asyncio
  async def test_asks_the_sandbox_lock_before_the_capability_and_not_the_capability_behind_a_lock(self) -> None:
    locked, _, locked_capability = reads_of({"in_rollout": True, "extension_exists": True, "sandbox_locked": True, "has_capability": True})
    assert await why_not_new_inbox(locked) == "sandbox_lock"
    locked_capability.assert_not_called()
    open_, open_sandbox, open_capability = reads_of({"in_rollout": True, "extension_exists": True, "sandbox_locked": False, "has_capability": False})
    assert await why_not_new_inbox(open_) == "no_capability"
    assert open_sandbox.call_count == 1
    assert open_capability.call_count == 1


def _new_page_redirects(why: NotNewInboxReason | None) -> bool:
  return why is not None and why != "no_extension"


def _workspace_redirects(why: NotNewInboxReason | None) -> bool:
  return why is None


class TestNoBackAndForth:
  """The two routes, as they use the rule: the new page's route sends the request to the workspace for every reason
  but a missing extension (a 404 there), and the workspace's route sends it to the new page only when there is no
  reason."""

  @pytest.mark.parametrize("facts", EVERY_CASE, ids=_id)
  @pytest.mark.asyncio
  async def test_at_most_one_redirect(self, facts: dict[str, bool]) -> None:
    why = await why_not_new_inbox(reads_of(facts)[0])
    # Never both: whichever route a request is sent to, that route stays.
    assert not (_new_page_redirects(why) and _workspace_redirects(why))
    for start in ("new", "workspace"):
      at = start
      hops = 0
      while hops < 4 and (_new_page_redirects(why) if at == "new" else _workspace_redirects(why)):
        at = "workspace" if at == "new" else "new"
        hops += 1
      assert hops <= 1, f"from the {start} address"
      # Where it ends is the company's inbox, whichever address was asked for.
      if why is None:
        assert at == "new"
      elif why != "no_extension":
        assert at == "workspace"


def _sandbox(value: bool) -> AsyncMock:
  return AsyncMock(return_value=value)


class TestCompanyInboxReads:
  def test_is_in_the_rollout_only_for_a_listed_company_and_never_without_one(self, mocks: dict[str, Any]) -> None:
    mocks["env"].setattr(settings, "INKORG_V2_COMPANY_IDS", "company-1")
    assert company_inbox_reads(SESSION, "company-1", _sandbox(False)).in_rollout is True
    assert company_inbox_reads(SESSION, "company-2", _sandbox(False)).in_rollout is False
    assert company_inbox_reads(SESSION, None, _sandbox(False)).in_rollout is False
    mocks["env"].setattr(settings, "INKORG_V2_COMPANY_IDS", "*")
    assert company_inbox_reads(SESSION, "company-2", _sandbox(False)).in_rollout is True
    assert company_inbox_reads(SESSION, None, _sandbox(False)).in_rollout is False
    assert company_inbox_reads(SESSION, "", _sandbox(False)).in_rollout is False

  def test_asks_the_installation_for_the_invoice_inbox_extension(self, mocks: dict[str, Any]) -> None:
    assert company_inbox_reads(SESSION, "company-1", _sandbox(False)).extension_exists is True
    mocks["definition"].assert_called_with("general", "invoice-inbox")
    mocks["definition"].return_value = None
    assert company_inbox_reads(SESSION, "company-1", _sandbox(False)).extension_exists is False

  @pytest.mark.asyncio
  async def test_reads_the_sandbox_lock_from_the_callers_settings_read_and_only_when_asked(self, mocks: dict[str, Any]) -> None:
    is_sandbox = _sandbox(True)
    reads = company_inbox_reads(SESSION, "company-1", is_sandbox)
    is_sandbox.assert_not_called()
    assert await reads.sandbox_locked() is True  # type: ignore[misc]
    assert await company_inbox_reads(SESSION, "company-1", _sandbox(False)).sandbox_locked() is False  # type: ignore[misc]

  @pytest.mark.asyncio
  async def test_needs_no_capability_a_company_on_any_plan_holds_it_and_nothing_is_read(self, mocks: dict[str, Any]) -> None:
    mocks["capability"].return_value = False
    assert await company_inbox_reads(SESSION, "company-1", _sandbox(False)).has_capability() is True  # type: ignore[misc]
    assert await company_inbox_reads(SESSION, None, _sandbox(False)).has_capability() is True  # type: ignore[misc]
    mocks["capability"].assert_not_called()

  @pytest.mark.asyncio
  async def test_answers_the_new_page_for_a_listed_company_on_any_plan_and_the_reason_for_every_other(self, mocks: dict[str, Any]) -> None:
    mocks["env"].setattr(settings, "INKORG_V2_COMPANY_IDS", "company-1")
    mocks["capability"].return_value = False
    assert await why_not_new_inbox(company_inbox_reads(SESSION, "company-1", _sandbox(False))) is None
    assert await why_not_new_inbox(company_inbox_reads(SESSION, "company-2", _sandbox(False))) == "outside_rollout"
    assert await why_not_new_inbox(company_inbox_reads(SESSION, "company-1", _sandbox(True))) == "sandbox_lock"
    mocks["definition"].return_value = None
    assert await why_not_new_inbox(company_inbox_reads(SESSION, "company-1", _sandbox(False))) == "no_extension"


class TestIsInboxWorkspace:
  def test_is_the_invoice_inbox_workspace_alone(self) -> None:
    assert is_inbox_workspace("general", "invoice-inbox") is True
    assert is_inbox_workspace("general", "arcim-migration") is False
    assert is_inbox_workspace("other", "invoice-inbox") is False


def _parse(href: str) -> tuple[str, list[tuple[str, str]], str]:
  url = urlsplit(f"https://app.example{href}")
  return url.path, parse_qsl(url.query), url.fragment


class TestInkorgHrefFromWorkspaceQuery:
  def test_is_the_new_page_itself_for_an_address_without_parameters(self) -> None:
    assert inkorg_href_from_workspace_query({}) == "/inkorg"

  def test_keeps_the_document_to_open_as_the_new_pages_focus(self) -> None:
    assert inkorg_href_from_workspace_query({"fokus": "item-1"}) == "/inkorg?fokus=item-1"
    assert inkorg_href_from_workspace_query({"fokus": "forsta"}) == "/inkorg?fokus=forsta"

  def test_keeps_the_view_and_the_list_to_return_to_beside_a_document(self) -> None:
    assert inkorg_href_from_workspace_query({"view": "missing"}) == "/inkorg?view=missing"
    href = inkorg_href_from_workspace_query({"tillbaka": "/att-bokfora?filter=att-matcha", "fokus": "item-1", "view": "door:email"})
    path, params, _ = _parse(href)
    assert path == "/inkorg"
    assert [k for k, _ in params] == ["view", "fokus", "tillbaka"]
    assert dict(params) == {"view": "door:email", "fokus": "item-1", "tillbaka": "/att-bokfora?filter=att-matcha"}

  def test_drops_the_list_to_return_to_when_no_document_is_asked_for(self) -> None:
    assert inkorg_href_from_workspace_query({"tillbaka": "/att-bokfora"}) == "/inkorg"
    assert inkorg_href_from_workspace_query({"tillbaka": "/att-bokfora", "view": "missing"}) == "/inkorg?view=missing"

  def test_drops_every_parameter_the_new_page_does_not_read(self) -> None:
    assert inkorg_href_from_workspace_query({"utm_source": "mail", "item": "item-1", "id": "item-1", "inbox_item_id": "item-1", "tab": "done"}) == "/inkorg"
    assert inkorg_href_from_workspace_query({"utm_source": "mail", "fokus": "item-1", "next": "https://elsewhere.example"}) == "/inkorg?fokus=item-1"

  def test_takes_the_first_value_of_a_repeated_parameter_and_leaves_out_an_empty_one(self) -> None:
    assert inkorg_href_from_workspace_query({"fokus": ["item-1", "item-2"], "view": ["missing", "door:email"]}) == "/inkorg?view=missing&fokus=item-1"
    assert inkorg_href_from_workspace_query({"fokus": "", "view": None}) == "/inkorg"
    assert inkorg_href_from_workspace_query({"fokus": []}) == "/inkorg"

  def test_keeps_a_value_one_value_it_cannot_add_a_parameter_a_fragment_or_another_address(self) -> None:
    href = inkorg_href_from_workspace_query({"fokus": "item-1&view=missing#top", "view": "portal:Exempel Å & Ö"})
    assert href.startswith("/inkorg?")
    assert "#" not in href
    path, params, fragment = _parse(href)
    assert path == "/inkorg"
    assert fragment == ""
    assert dict(params)["fokus"] == "item-1&view=missing#top"
    assert dict(params)["view"] == "portal:Exempel Å & Ö"
    assert [k for k, _ in params].count("view") == 1
