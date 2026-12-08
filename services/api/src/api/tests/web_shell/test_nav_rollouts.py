"""navRollouts (api.web_shell.nav_rollouts): the agent picture and the Chatt row.

Ports of Accounted's src/lib/navigation/__tests__/chat-row-rollout.test.ts and the "navRollouts: the agent picture"
block of agent-picture-rollout.test.ts (web_shell.api.02); the Agenter area half of the latter is
apps/web/src/lib/navigation/agent-picture-rollout.test.ts. The menu and the assistant's map of it read the same
answer, so both keep the Chatt row for as long as some company has the chat.

The switches are platform's (api.common.env_switches, platform.api.10), PortStubs until it lands; nav_rollouts then
answers each flag's default (the agent picture off, the Chatt row shown). The cases that set a switch are needs_stub.
The original stubbed process.env; these set the settings the switches will read, under Accounted's variable names
(FORTKNOX_ prefixed in the environment, as every setting).
"""

import pytest
from api.settings import settings
from api.web_shell.nav_rollouts import nav_rollouts

COMPANY = "aaaaaaaa-0000-4000-8000-000000000001"


def setting(monkeypatch: pytest.MonkeyPatch, name: str, value: str) -> None:
  monkeypatch.setattr(settings, name, value, raising=False)


class TestTheAgentPicture:
  def test_is_off_for_every_company_while_the_switch_is_unset(self) -> None:
    assert nav_rollouts(COMPANY)["agentPictureEnabled"] is False
    assert nav_rollouts(None)["agentPictureEnabled"] is False

  @pytest.mark.needs_stub("api.common.env_switches.is_agent_picture_enabled")
  def test_is_on_for_the_companies_the_switch_names_and_for_all_with_star(self, monkeypatch: pytest.MonkeyPatch) -> None:
    setting(monkeypatch, "AGENT_PICTURE_COMPANY_IDS", COMPANY)
    assert nav_rollouts(COMPANY)["agentPictureEnabled"] is True
    assert nav_rollouts("another-company")["agentPictureEnabled"] is False
    setting(monkeypatch, "AGENT_PICTURE_COMPANY_IDS", "*")
    assert nav_rollouts("another-company")["agentPictureEnabled"] is True


class TestTheChattRow:
  def test_is_there_for_every_company_while_the_chat_is_switched_on(self) -> None:
    assert nav_rollouts("company-1")["assistantChatEnabled"] is True
    assert nav_rollouts(None)["assistantChatEnabled"] is True

  @pytest.mark.needs_stub("api.common.env_switches.assistant_chat_row_shown")
  def test_stays_for_a_company_without_the_chat_while_another_still_has_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
    # The row leads to what replaced the chat.
    setting(monkeypatch, "ASSISTANT_CHAT_ENABLED", "false")
    setting(monkeypatch, "ASSISTANT_CHAT_COMPANY_IDS", "company-1")
    setting(monkeypatch, "ASSISTANT_CHAT_UNTIL", "2099-12-31")
    assert nav_rollouts("company-1")["assistantChatEnabled"] is True
    assert nav_rollouts("company-2")["assistantChatEnabled"] is True

  @pytest.mark.needs_stub("api.common.env_switches.assistant_chat_row_shown")
  def test_goes_for_everyone_once_nobody_has_the_chat(self, monkeypatch: pytest.MonkeyPatch) -> None:
    setting(monkeypatch, "ASSISTANT_CHAT_ENABLED", "false")
    assert nav_rollouts("company-1")["assistantChatEnabled"] is False
    setting(monkeypatch, "ASSISTANT_CHAT_COMPANY_IDS", "company-1")
    setting(monkeypatch, "ASSISTANT_CHAT_UNTIL", "2000-12-31")
    assert nav_rollouts("company-1")["assistantChatEnabled"] is False
