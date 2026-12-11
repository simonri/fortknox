"""src/lib/attribution: format-actor.test.ts, person-names.test.ts and acting-byra.test.ts.

The TS suites mocked the profiles and team_members reads; here the rows are real. format-actor's outputs are also
pinned by the parity fixture (test_parity_attribution.py).
"""

import json
import re
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.api_keys.service import OAUTH_MCP_KEY_NAME
from api.companies.attribution import (
  RESERVED_OAUTH_KEY_NAME,
  SV_ATTRIBUTION_WORDS,
  UNNAMED_CREATOR,
  Creator,
  acting_byra_name,
  agent_display_name,
  attribution_words_from,
  creator_fields,
  creator_of,
  format_actor_attribution,
  mcp_client_display_name,
  resolve_creators,
  resolve_person_names,
)
from api.tests.fixtures.pg import insert_user
from api.tests.tenancy.conftest import new_team
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

MESSAGES = Path(__file__).resolve().parents[6] / "apps/web/src/messages"
SV = json.loads((MESSAGES / "sv.json").read_text())
EN = json.loads((MESSAGES / "en.json").read_text())


def translator(messages: dict[str, str]) -> Any:
  """A translator over one message namespace, the way next-intl fills {placeholders}."""

  def t(key: str, values: dict[str, str] | None = None) -> str:
    values = values or {}
    return re.sub(r"\{(\w+)\}", lambda m: values.get(m.group(1), "{" + m.group(1) + "}"), messages[key])

  return t


class TestAgentDisplayName:
  def test_drops_the_provider_suffix_a_connector_label_carries(self) -> None:
    assert agent_display_name("api_key", "Claude (Anthropic)") == "Claude"
    assert agent_display_name("api_key", "ChatGPT (OpenAI)") == "ChatGPT"
    assert agent_display_name("mcp_oauth", "Grok (xAI)") == "Grok"
    assert agent_display_name("mcp_oauth", "Copilot Studio (Microsoft)") == "Copilot Studio"
    assert agent_display_name("api_key", "Cursor") == "Cursor"

  def test_names_a_registered_client_by_its_own_name(self) -> None:
    assert agent_display_name("api_key", "Lagerroboten (registered client)") == "Lagerroboten"

  def test_reads_the_reserved_oauth_key_name_as_a_neutral_ai_connection(self) -> None:
    assert agent_display_name("api_key", RESERVED_OAUTH_KEY_NAME) == "AI-anslutning"
    assert agent_display_name("mcp_oauth", None) == "AI-anslutning"

  def test_keeps_a_manual_keys_and_a_service_accounts_own_name(self) -> None:
    assert agent_display_name("api_key", "Lagerskript") == "Lagerskript"
    assert agent_display_name("api_key", "Lager (test)") == "Lager (test)"
    assert agent_display_name("service_account", "Lager") == "Lager"

  def test_names_the_actors_without_a_label_by_what_they_are(self) -> None:
    assert agent_display_name("api_key", None) == "En API-nyckel"
    assert agent_display_name("service_account", "  ") == "Ett tjänstekonto"
    assert agent_display_name("agent_chat", "Chatt 12") == "Assistenten"
    assert agent_display_name("cron", "avskrivningar") == "Schemalagd körning"
    assert agent_display_name("system", None) == "Systemet"

  def test_reads_a_person_as_their_label(self) -> None:
    assert agent_display_name("user", "anna@example.se") == "anna@example.se"
    assert agent_display_name("user", None) == "En användare"

  def test_keeps_a_generic_word_lower_case_inside_a_sentence(self) -> None:
    assert agent_display_name("agent_chat", None, SV_ATTRIBUTION_WORDS, inline=True) == "assistenten"


PERSON = "Jonas Ek"


class TestFormatActorAttribution:
  def test_names_a_connector_and_the_person_it_acted_for(self) -> None:
    assert format_actor_attribution("api_key", "Claude (Anthropic)", PERSON) == "Claude åt Jonas Ek"
    assert format_actor_attribution("mcp_oauth", "ChatGPT (OpenAI)", PERSON) == "ChatGPT åt Jonas Ek"

  def test_names_a_manual_key_by_its_name(self) -> None:
    assert format_actor_attribution("api_key", "Lagerskript", PERSON) == "Lagerskript åt Jonas Ek"

  def test_names_a_service_account_and_its_sponsor(self) -> None:
    assert format_actor_attribution("service_account", "Lager", PERSON) == "Tjänstekontot Lager åt Jonas Ek"
    assert format_actor_attribution("service_account", None, PERSON) == "Ett tjänstekonto åt Jonas Ek"

  def test_names_the_assistant_and_the_person_who_chatted(self) -> None:
    assert format_actor_attribution("agent_chat", None, PERSON) == "Assistenten åt Jonas Ek"

  def test_reads_the_reserved_oauth_key_as_an_ai_connection(self) -> None:
    assert format_actor_attribution("api_key", OAUTH_MCP_KEY_NAME, PERSON) == "AI-anslutning åt Jonas Ek"

  def test_answers_the_agent_alone_when_the_person_is_unknown(self) -> None:
    assert format_actor_attribution("api_key", "Claude (Anthropic)") == "Claude"
    assert format_actor_attribution("agent_chat", person_name=" ") == "Assistenten"
    assert format_actor_attribution("service_account", "Lager", None) == "Tjänstekontot Lager"

  def test_never_says_a_scheduled_run_or_the_system_acted_for_someone(self) -> None:
    assert format_actor_attribution("cron", "avskrivningar", PERSON) == "Schemalagd körning"
    assert format_actor_attribution("system", None, PERSON) == "Systemet"

  def test_reads_a_person_as_the_person_an_unknown_type_included(self) -> None:
    assert format_actor_attribution("user", "jonas@ek.se", PERSON) == "Jonas Ek"
    assert format_actor_attribution("user", "jonas@ek.se") == "jonas@ek.se"
    assert format_actor_attribution(None, None) == "En användare"

  def test_keeps_a_generic_word_lower_case_inside_a_sentence_and_a_name_as_it_is(self) -> None:
    words = SV_ATTRIBUTION_WORDS
    assert format_actor_attribution("agent_chat", None, PERSON, words, inline=True) == "assistenten åt Jonas Ek"
    assert format_actor_attribution("service_account", "Lager", PERSON, words, inline=True) == "tjänstekontot Lager åt Jonas Ek"
    assert format_actor_attribution("api_key", "Claude (Anthropic)", PERSON, words, inline=True) == "Claude åt Jonas Ek"


class TestTheWords:
  def test_pins_the_reserved_name_to_the_one_the_oauth_token_route_mints(self) -> None:
    assert RESERVED_OAUTH_KEY_NAME == OAUTH_MCP_KEY_NAME

  def test_strips_every_provider_suffix_the_records_carry(self) -> None:
    # credentialActor (lib/auth/api-keys.ts, auth's) labels an OAuth client's key with CONNECTOR_LABELS[client]:
    # the labels it gives these four clients.
    for label in ("Claude (Anthropic)", "ChatGPT (OpenAI)", "Grok (xAI)", "Cursor"):
      assert "(" not in agent_display_name("mcp_oauth", label)

  def test_reads_the_same_in_swedish_from_the_messages_as_the_built_in_words(self) -> None:
    words = attribution_words_from(translator(SV["attribution"]))
    assert format_actor_attribution("service_account", "Lager", "Jonas Ek", words) == format_actor_attribution("service_account", "Lager", "Jonas Ek")
    for field in ("ai_connection", "assistant", "scheduled_run", "system", "service_account_plain", "api_key_plain", "unknown_person"):
      assert getattr(words, field) == getattr(SV_ATTRIBUTION_WORDS, field)

  def test_reads_in_english_from_the_english_messages(self) -> None:
    words = attribution_words_from(translator(EN["attribution"]))
    assert format_actor_attribution("agent_chat", None, "Jonas Ek", words) == "The assistant for Jonas Ek"
    assert format_actor_attribution("api_key", "Claude (Anthropic)", "Jonas Ek", words) == "Claude for Jonas Ek"


class TestMcpClientDisplayName:
  def test_names_the_product_behind_a_stored_mcp_client_label(self) -> None:
    assert mcp_client_display_name("claude-connector") == "Claude"
    assert mcp_client_display_name("claude-desktop") == "Claude"
    assert mcp_client_display_name("claude-code") == "Claude Code"
    assert mcp_client_display_name("chatgpt") == "ChatGPT"
    assert mcp_client_display_name("Cursor") == "Cursor"

  def test_shows_no_free_text_marker(self) -> None:
    assert mcp_client_display_name("other") is None
    assert mcp_client_display_name("jonas-run-17") is None
    assert mcp_client_display_name(None) is None
    assert mcp_client_display_name("") is None

  def test_reads_as_the_agent_and_the_person_it_saved_a_fact_for(self) -> None:
    sv_words = attribution_words_from(translator(SV["attribution"]))
    en_words = attribution_words_from(translator(EN["attribution"]))
    deleted = EN["settings"]["memory_creator_deleted"]
    assert format_actor_attribution("mcp_oauth", mcp_client_display_name("claude-connector"), "Jonas Ek", sv_words, inline=True) == "Claude åt Jonas Ek"
    assert format_actor_attribution("mcp_oauth", mcp_client_display_name("other"), "Jonas Ek", sv_words, inline=True) == "AI-anslutning åt Jonas Ek"
    assert format_actor_attribution("mcp_oauth", mcp_client_display_name("chatgpt"), deleted, en_words, inline=True) == "ChatGPT for a deleted user"
    assert format_actor_attribution("user", None, None, sv_words, inline=True) == "en användare"


async def _profile(session: AsyncSession, *, email: str | None, full_name: str | None, deleted: bool = False, anonymized: bool = False) -> UUID:
  user_id = await insert_user(session)
  await session.execute(
    text(
      "INSERT INTO profiles (id, email, full_name, deleted_at, anonymized_at) VALUES (:u, :e, :n, CASE WHEN :d THEN now() END, CASE WHEN :a THEN now() END)"
    ),
    {"u": user_id, "e": email, "n": full_name, "d": deleted, "a": anonymized},
  )
  return user_id


def _profile_reads(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, *, fail: set[int] = frozenset()) -> list[int]:
  """Spy on the profiles reads: each read's id count; the reads numbered in `fail` (1-based) raise."""
  sizes: list[int] = []
  real = session.execute

  async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
    if "FROM profiles" in str(statement):
      sizes.append(len(statement.compile().params["id_1"]))
      if len(sizes) in fail:
        raise RuntimeError("boom")
    return await real(statement, *args, **kwargs)

  monkeypatch.setattr(session, "execute", execute)
  return sizes


@pytest.mark.asyncio
class TestResolvePersonNames:
  async def test_names_a_person_by_full_name_else_email_reading_only_the_distinct_ids(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    u1 = await _profile(session, email="jonas@example.com", full_name=" Jonas Ek ")
    u2 = await _profile(session, email="anna@example.com", full_name=None)
    u3 = await _profile(session, email=None, full_name=None)
    reads = _profile_reads(session, monkeypatch)
    names = await resolve_person_names(session, [u1, u2, u1, None, u3, ""])
    assert names == {str(u1): "Jonas Ek", str(u2): "anna@example.com"}
    assert reads == [3]

  async def test_reads_nothing_without_an_id(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    reads = _profile_reads(session, monkeypatch)
    assert await resolve_person_names(session, [None, None]) == {}
    assert reads == []

  async def test_leaves_names_out_when_the_read_fails_instead_of_failing_the_caller(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    u1 = await _profile(session, email="jonas@example.com", full_name="Jonas Ek")
    _profile_reads(session, monkeypatch, fail={1})
    assert await resolve_person_names(session, [u1]) == {}

  async def test_reads_in_chunks_of_at_most_100_ids(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    last = await _profile(session, email="x@example.com", full_name=None)
    ids = [*[uuid4() for _ in range(149)], last]
    reads = _profile_reads(session, monkeypatch)
    names = await resolve_person_names(session, ids)
    assert reads == [100, 50]
    assert names[str(last)] == "x@example.com"


@pytest.mark.asyncio
class TestResolveCreators:
  async def test_names_a_creator_by_full_name_only_never_reading_the_email(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    u1 = await _profile(session, email="jonas@example.com", full_name=" Jonas Ek ")
    u2 = await _profile(session, email="anna@example.com", full_name=None)
    u3 = await _profile(session, email=None, full_name=None, deleted=True, anonymized=True)
    u4 = uuid4()
    statements: list[str] = []
    real = session.execute

    async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
      statements.append(str(statement))
      return await real(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", execute)
    creators = await resolve_creators(session, [u1, u2, u1, None, u3, u4])
    assert creators == {
      str(u1): Creator(name="Jonas Ek", deleted=False),
      str(u2): Creator(name=None, deleted=False),
      str(u3): Creator(name=None, deleted=True),
    }
    assert len(statements) == 1
    assert "profiles.email" not in statements[0]
    assert "@" not in repr(creators)

  async def test_reads_an_unread_profile_as_unnamed_and_a_row_without_a_creator_as_no_one(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    u1 = await _profile(session, email=None, full_name="Jonas Ek")
    _profile_reads(session, monkeypatch, fail={1})
    creators = await resolve_creators(session, [u1])
    assert creators == {}
    assert creator_of(creators, u1) == UNNAMED_CREATOR
    assert creator_of(creators, None) is None

  async def test_treats_a_tombstone_with_a_leftover_name_as_deleted(self, session: AsyncSession) -> None:
    u1 = await _profile(session, email=None, full_name="Kvar", anonymized=True)
    assert (await resolve_creators(session, [u1]))[str(u1)] == Creator(name=None, deleted=True)


class TestCreatorFields:
  def test_carries_the_name_or_that_the_account_is_deleted_and_nothing_else(self) -> None:
    assert creator_fields(Creator(name="Jonas Ek", deleted=False)) == {"created_by": "Jonas Ek"}
    assert creator_fields(Creator(name=None, deleted=True)) == {"created_by_deleted": True}
    assert creator_fields(UNNAMED_CREATOR) == {}
    assert creator_fields(None) == {}


@pytest.mark.asyncio
class TestActingByraName:
  async def test_names_a_byra_team_the_user_is_a_member_of_trimmed(self, session: AsyncSession) -> None:
    user = await insert_user(session)
    team = await new_team(session, user, kind="byra", name=" Byrån AB ")
    assert await acting_byra_name(session, team, user) == "Byrån AB"

  async def test_never_counts_a_personal_team_a_blank_name_or_a_missing_membership(self, session: AsyncSession) -> None:
    user = await insert_user(session)
    personal = await new_team(session, user, kind="personal", name="Personal")
    assert await acting_byra_name(session, personal, user) is None
    blank = await new_team(session, user, kind="byra", name="  ")
    assert await acting_byra_name(session, blank, user) is None
    other = await insert_user(session)
    foreign = await new_team(session, other, kind="byra", name="Annan byrå")
    assert await acting_byra_name(session, foreign, user) is None

  async def test_does_not_look_anything_up_for_a_company_without_a_team(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(session, "execute", lambda *a, **k: calls.append(a))
    assert await acting_byra_name(session, None, uuid4()) is None
    assert calls == []
