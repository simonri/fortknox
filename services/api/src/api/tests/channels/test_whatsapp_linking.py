"""Port of src/extensions/general/whatsapp-inbox/__tests__/linking.test.ts: link codes and the active link of a phone, on Postgres."""

import hashlib
import hmac
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.documents.repository import Fetched
from api.tests.channels.whatsapp_harness import PHONE, Chat, Linked, ago
from api.tests.fixtures.pg import insert_user
from api.whatsapp import repository
from api.whatsapp.linking import (
  CODE_ALPHABET,
  MAX_CODES_PER_TTL_WINDOW,
  LinkCodeRateLimitError,
  consume_link_code,
  hash_link_code,
  looks_like_link_code,
  lookup_active_link,
  mint_link_code,
  normalize_link_code,
)
from api.whatsapp.phone_crypto import hash_phone
from api.whatsapp.rows import PhoneLink

pytestmark = pytest.mark.usefixtures("whatsapp_settings")

CODE = "AC-7KP4QF"
CODES = "whatsapp_link_codes"


@pytest_asyncio.fixture
async def user(chat: Chat) -> UUID:
  return await insert_user(chat.session)


def fails(chat: Chat, statement: str, message: str) -> None:
  async def failing(*_: Any) -> Fetched:
    return Fetched(rows=[], error={"code": "57014", "message": message})

  chat.patch.setattr(repository, statement, failing)


class TestNormalizeLinkCode:
  def test_accepts_the_canonical_form(self) -> None:
    assert normalize_link_code(CODE) == CODE

  def test_uppercases_and_trims(self) -> None:
    assert normalize_link_code("  ac-7kp4qf ") == CODE

  def test_tolerates_a_missing_prefix_when_digits_disambiguate_and_inner_whitespace(self) -> None:
    assert normalize_link_code("7KP4QF") == CODE
    assert normalize_link_code("AC 7KP4QF") == CODE
    # An all-letter body needs the prefix: a bare one would collide with ordinary words.
    assert normalize_link_code("AC-QSTVWX") == "AC-QSTVWX"
    assert normalize_link_code("QSTVWX") is None

  @pytest.mark.parametrize("given", ["AC-7KP4Q1", "AC-7KP4QO"])
  def test_rejects_ambiguous_characters_outside_the_alphabet(self, given: str) -> None:
    assert normalize_link_code(given) is None

  @pytest.mark.parametrize("given", ["hej hej", "hejhej", "AC-7KP4Q", "AC-7KP4QFF", "", None])
  def test_rejects_free_text_and_wrong_lengths(self, given: str | None) -> None:
    assert normalize_link_code(given) is None

  def test_looks_like_link_code_mirrors_normalize_link_code(self) -> None:
    assert looks_like_link_code("ac-7kp4qf") is True
    assert looks_like_link_code("lunch med anna") is False


class TestHashLinkCode:
  def test_is_an_hmac_under_the_server_pepper_never_a_bare_sha256(self) -> None:
    # 30^6 codes behind a fixed 'AC-' prefix is enumerable offline in about a second: an unpeppered digest would protect nothing.
    assert hash_link_code(CODE) == hmac.new(b"test-pepper", CODE.encode(), hashlib.sha256).hexdigest()
    assert hash_link_code(CODE) != hashlib.sha256(CODE.encode()).hexdigest()

  def test_changes_with_the_pepper(self, whatsapp_settings: pytest.MonkeyPatch) -> None:
    hashed = hash_link_code(CODE)
    whatsapp_settings.setattr("api.settings.settings.WHATSAPP_PHONE_HASH_KEY", "another-pepper")
    assert hash_link_code(CODE) != hashed


@pytest.mark.asyncio
class TestMintLinkCode:
  async def test_mints_a_prefixed_code_from_the_ambiguity_free_alphabet_with_a_10_min_ttl(self, chat: Chat, user: UUID) -> None:
    before = datetime.now(UTC)
    minted = await mint_link_code(chat.session, user)
    assert re.fullmatch(r"AC-[A-Z2-9]{6}", minted.code)
    assert set(minted.code[3:]) <= set(CODE_ALPHABET)
    assert timedelta(minutes=9) < datetime.fromisoformat(minted.expires_at) - before <= timedelta(minutes=10, seconds=5)
    [row] = await chat.rows(CODES)
    assert (row["user_id"], row["code_hash"], row["used_at"]) == (user, hash_link_code(minted.code), None)

  async def test_raises_when_the_insert_fails(self, chat: Chat, user: UUID) -> None:
    fails(chat, "insert_link_code", "boom")
    with pytest.raises(RuntimeError, match="boom"):
      await mint_link_code(chat.session, user)

  async def test_burns_the_callers_earlier_unused_codes_so_only_the_newest_works(self, chat: Chat, user: UUID) -> None:
    someone_else = await insert_user(chat.session)
    first = await mint_link_code(chat.session, user)
    theirs = await mint_link_code(chat.session, someone_else)
    second = await mint_link_code(chat.session, user)
    assert await consume_link_code(chat.session, first.code) is None
    assert await consume_link_code(chat.session, second.code) == user
    assert await consume_link_code(chat.session, theirs.code) == someone_else

  async def test_refuses_to_mint_once_the_caller_has_burned_through_the_window_quota(self, chat: Chat, user: UUID) -> None:
    for _ in range(MAX_CODES_PER_TTL_WINDOW):
      await mint_link_code(chat.session, user)
    with pytest.raises(LinkCodeRateLimitError):
      await mint_link_code(chat.session, user)


@pytest.mark.asyncio
class TestConsumeLinkCode:
  async def used_at(self, chat: Chat) -> datetime | None:
    [row] = await chat.rows(CODES)
    return row["used_at"]

  async def test_consumes_a_valid_unused_code(self, chat: Chat, user: UUID) -> None:
    await chat.mint(user)
    assert await consume_link_code(chat.session, "ac-7kp4qf") == user
    assert await self.used_at(chat) is not None

  async def test_rejects_an_expired_code(self, chat: Chat, user: UUID) -> None:
    await chat.mint(user, expires=ago(seconds=1))
    assert await consume_link_code(chat.session, CODE) is None
    assert await self.used_at(chat) is None

  async def test_rejects_an_already_used_code(self, chat: Chat, user: UUID) -> None:
    used = ago(minutes=1)
    await chat.mint(user, used=used)
    assert await consume_link_code(chat.session, CODE) is None
    assert await self.used_at(chat) == used

  async def test_loses_the_claim_race_gracefully(self, chat: Chat, user: UUID) -> None:
    await chat.mint(user)
    find = repository.find_link_code

    async def then_someone_else_wins(session: Any, code_hash: str) -> Fetched:
      found = await find(session, code_hash)
      await repository.burn_link_codes(session, user, datetime.now(UTC))
      return found

    chat.patch.setattr(repository, "find_link_code", then_someone_else_wins)
    assert await consume_link_code(chat.session, CODE) is None

  async def test_rejects_unknown_codes_without_touching_anything(self, chat: Chat, user: UUID) -> None:
    await chat.mint(user)
    assert await consume_link_code(chat.session, "AC-7KP4QG") is None
    assert await self.used_at(chat) is None

  async def test_reports_a_failed_lookup_as_transient_not_as_a_bad_code(self, chat: Chat, user: UUID) -> None:
    await chat.mint(user)
    fails(chat, "find_link_code", "connection reset")
    assert await consume_link_code(chat.session, CODE) == "transient_error"
    assert await self.used_at(chat) is None

  async def test_reports_a_failed_claim_as_transient(self, chat: Chat, user: UUID) -> None:
    await chat.mint(user)
    fails(chat, "claim_link_code", "canceling statement due to statement timeout")
    assert await consume_link_code(chat.session, CODE) == "transient_error"
    assert await self.used_at(chat) is None

  async def test_short_circuits_on_non_code_text_without_any_query(self, chat: Chat) -> None:
    fails(chat, "find_link_code", "asked for a text that is no code")
    assert await consume_link_code(chat.session, "hej!") is None


@pytest.mark.asyncio
class TestLookupActiveLink:
  async def test_returns_the_active_link_of_a_bound_phone(self, linked: Linked) -> None:
    found = await lookup_active_link(linked.chat.session, hash_phone(PHONE))
    assert isinstance(found, PhoneLink)
    assert (found.id, found.user_id) == (linked.link, linked.user)

  async def test_returns_none_when_no_active_link_exists(self, chat: Chat, user: UUID) -> None:
    revoked = {"phone_enc": "enc", "phone_masked": "+46 70 *** ** 67", "revoked_at": ago(days=1)}
    await chat.insert("whatsapp_phone_links", user_id=user, phone_hash=hash_phone(PHONE), **revoked)
    assert await lookup_active_link(chat.session, hash_phone(PHONE)) is None

  async def test_reports_a_failed_lookup_as_transient_not_as_an_unlinked_phone(self, linked: Linked) -> None:
    # None would send a linked user through the unknown-sender path: the greeting and a second link flow.
    fails(linked.chat, "find_active_link", "canceling statement due to statement timeout")
    assert await lookup_active_link(linked.chat.session, hash_phone(PHONE)) == "transient_error"
