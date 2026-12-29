"""Port of src/lib/providers/__tests__/consent-tokens.test.ts (21 cases): the tokens that open a customer's
books are sealed at rest, a legacy plaintext one is read and then sealed. The rows are real, where the TS recorded calls."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.accounts.ops import DbResult, attempt
from api.migration_providers import consent_tokens
from api.migration_providers.consent_tokens import (
  LegacySeal,
  open_consent_token,
  read_consent_tokens,
  reseal_consent_tokens,
  save_consent_tokens,
  seal_consent_token,
  seal_legacy_consent_tokens,
  update_consent_tokens,
)
from api.tests.import_export.arcim import insert_consent
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# The shapes of the stored values: a Fortnox/Visma JWT, a Briox/BL uuid, a Bokio API token. None contains a colon, which is
# what the prefix relies on.
JWT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.c2lnbmF0dXJl"
REFRESH = "0f8fad5b-d9cb-469f-a165-70867728950e"
BOKIO = "Ym9raW8tYXBpLXRva2VuLWV4YW1wbGU="
KEY = "PERSONNUMMER_ENCRYPTION_KEY"


@pytest.fixture(autouse=True)
def key(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setenv(KEY, "test-personnummer-key")


@pytest.fixture
def no_key(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(consent_tokens, "_env_key", lambda: "")


class Rows:
  def __init__(self, session: AsyncSession, company: UUID) -> None:
    self.session, self.company = session, company

  async def add(self, access: str = JWT, refresh: str | None = REFRESH, provider: str = "fortnox") -> str:
    """A row as an older release or a sealing one stored it."""
    consent = await insert_consent(self.session, self.company, provider=provider)
    await self.session.execute(
      text("INSERT INTO provider_consent_tokens (consent_id, provider, access_token, refresh_token) VALUES (:c, :p, :a, :r)"),
      {"c": consent, "p": provider, "a": access, "r": refresh},
    )
    return consent

  async def row(self, consent: str) -> dict[str, Any]:
    found = await self.session.execute(text("SELECT * FROM provider_consent_tokens WHERE consent_id = :c"), {"c": consent})
    row = dict(found.mappings().one())
    return {**row, "credential_revision": str(row["credential_revision"])}

  async def opened(self, consent: str) -> tuple[str, str | None]:
    """The stored pair opened; both must be sealed."""
    row = await self.row(consent)
    assert all(row[column] is None or row[column].startswith("pct1:") for column in ("access_token", "refresh_token"))
    return open_consent_token(row["access_token"]), row["refresh_token"] and open_consent_token(row["refresh_token"])


@pytest.fixture
def rows(session: AsyncSession, company: UUID) -> Rows:
  return Rows(session, company)


@pytest.fixture
def lost(monkeypatch: pytest.MonkeyPatch) -> None:
  """Every statement fails at the database."""

  async def fails(session: AsyncSession, _sql: str, *_args: Any) -> DbResult:
    return await attempt(session, "SELECT 1 / 0")

  monkeypatch.setattr(consent_tokens, "attempt", fails)


class TestSealing:
  @pytest.mark.parametrize("token", [JWT, REFRESH, BOKIO])
  def test_the_stored_value_does_not_contain_the_token_and_opens_again(self, token: str) -> None:
    sealed = seal_consent_token(token)
    assert sealed.startswith("pct1:")
    assert token not in sealed
    # A fresh IV per seal.
    assert seal_consent_token(token) != sealed
    assert open_consent_token(sealed) == token

  @pytest.mark.parametrize("token", [JWT, REFRESH, BOKIO])
  def test_a_legacy_plaintext_token_opens_as_is_even_without_the_key(self, no_key: None, token: str) -> None:
    assert open_consent_token(token) == token

  def test_refuses_to_seal_without_the_key(self, no_key: None) -> None:
    with pytest.raises(RuntimeError, match="PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED"):
      seal_consent_token(JWT)

  def test_does_not_open_a_value_sealed_under_another_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
    sealed = seal_consent_token(JWT)
    monkeypatch.setenv(KEY, "another-key")
    with pytest.raises(Exception):  # noqa: B017 (whatever the cipher raises)
      open_consent_token(sealed)


@pytest.mark.asyncio
class TestStoring:
  async def test_saves_both_tokens_sealed_and_every_other_column_as_given(self, rows: Rows) -> None:
    consent = await insert_consent(rows.session, rows.company)
    saved = await save_consent_tokens(
      rows.session,
      {
        "consent_id": consent,
        "provider": "fortnox",
        "access_token": JWT,
        "refresh_token": REFRESH,
        "token_expires_at": "2026-10-19T12:00:00.000Z",
        "provider_company_id": "acct-1",
      },
    )
    assert saved.error is None
    row = await rows.row(consent)
    assert (row["provider"], row["token_expires_at"].isoformat(), row["provider_company_id"]) == ("fortnox", "2026-10-19T12:00:00+00:00", "acct-1")
    assert await rows.opened(consent) == (JWT, REFRESH)

  async def test_keeps_a_missing_refresh_token_null(self, rows: Rows) -> None:
    consent = await insert_consent(rows.session, rows.company, provider="bokio")
    await save_consent_tokens(rows.session, {"consent_id": consent, "provider": "bokio", "access_token": BOKIO, "refresh_token": None})
    assert await rows.opened(consent) == (BOKIO, None)

  async def test_seals_the_tokens_of_an_update_and_leaves_the_rest_alone(self, rows: Rows) -> None:
    consent, other = await rows.add(access="old", refresh="kept"), await rows.add(access="other", provider="visma")
    await update_consent_tokens(rows.session, consent, {"access_token": JWT, "token_expires_at": "2026-10-19T12:00:00.000Z"})
    row = await rows.row(consent)
    assert open_consent_token(row["access_token"]) == JWT
    assert row["access_token"] != JWT
    assert (row["refresh_token"], row["token_expires_at"].isoformat()) == ("kept", "2026-10-19T12:00:00+00:00")
    assert (await rows.row(other))["access_token"] == "other"


@pytest.mark.asyncio
class TestReading:
  async def test_a_sealed_row_is_opened_and_not_plaintext(self, rows: Rows) -> None:
    consent = await rows.add(seal_consent_token(JWT), seal_consent_token(REFRESH))
    read = await read_consent_tokens(rows.session, consent)
    assert read.tokens is not None
    assert (read.tokens["access_token"], read.tokens["refresh_token"], read.plaintext) == (JWT, REFRESH, False)
    assert str(read.tokens["credential_revision"]) == (await rows.row(consent))["credential_revision"]

  @pytest.mark.parametrize(("sealed", "access", "refresh"), [(False, JWT, REFRESH), (True, JWT, REFRESH), (False, BOKIO, None)])
  async def test_a_legacy_row_holding_a_token_in_plaintext_says_so(self, rows: Rows, access: str, refresh: str | None, *, sealed: bool) -> None:
    consent = await rows.add(seal_consent_token(access) if sealed else access, refresh)
    read = await read_consent_tokens(rows.session, consent)
    assert read.plaintext is True
    assert read.tokens is not None
    assert (read.tokens["access_token"], read.tokens["refresh_token"]) == (access, refresh)

  async def test_reads_no_row_on_a_read_error(self, rows: Rows, lost: None) -> None:
    read = await read_consent_tokens(rows.session, await rows.add())
    assert read.tokens is None
    assert "division by zero" in str(read.error)


@pytest.mark.asyncio
class TestResealing:
  async def test_reseals_a_legacy_row_and_hands_out_the_new_revision(self, rows: Rows) -> None:
    consent = await rows.add()
    before = await rows.row(consent)
    revision = await reseal_consent_tokens(rows.session, consent, before)
    assert await rows.opened(consent) == (JWT, REFRESH)
    assert revision == (await rows.row(consent))["credential_revision"] != before["credential_revision"]

  async def test_keeps_the_old_revision_when_a_concurrent_rotation_won(self, rows: Rows) -> None:
    consent, stale = await rows.add(access="winner", refresh=None), str(uuid4())
    tokens = {"access_token": BOKIO, "refresh_token": None, "credential_revision": stale}
    assert await reseal_consent_tokens(rows.session, consent, tokens) == stale
    assert (await rows.row(consent))["access_token"] == "winner"

  async def test_keeps_the_old_revision_when_the_write_failed(self, rows: Rows, lost: None) -> None:
    consent = await rows.add()
    before = await rows.row(consent)
    assert await reseal_consent_tokens(rows.session, consent, before) == before["credential_revision"]
    assert await rows.row(consent) == before

  async def test_leaves_the_row_readable_as_it_was_when_the_key_is_missing(self, rows: Rows, no_key: None) -> None:
    consent = await rows.add()
    before = await rows.row(consent)
    assert await reseal_consent_tokens(rows.session, consent, before) == before["credential_revision"]
    assert await rows.row(consent) == before

  async def test_does_not_reseal_a_row_without_a_revision_to_guard_on(self, rows: Rows) -> None:
    consent = await rows.add()
    assert await reseal_consent_tokens(rows.session, consent, {"access_token": JWT}) is None
    assert (await rows.row(consent))["access_token"] == JWT


@pytest.mark.asyncio
class TestSealLegacyConsentTokens:
  """The rows written before the seal that no read or refresh touches again: the provider OAuth cleanup cron seals them a
  batch at a time."""

  async def test_seals_every_legacy_row_once(self, rows: Rows) -> None:
    both, access_only = await rows.add(), await rows.add(refresh=None, provider="bokio")
    refresh_only, done = await rows.add(seal_consent_token(BOKIO), provider="visma"), await rows.add(seal_consent_token(JWT), None, "briox")
    kept = await rows.row(done)
    assert await seal_legacy_consent_tokens(rows.session) == LegacySeal(found=3, sealed=3)
    assert [await rows.opened(consent) for consent in (both, access_only, refresh_only)] == [(JWT, REFRESH), (JWT, None), (BOKIO, REFRESH)]
    assert await rows.row(done) == kept
    # Nothing is written once every row is sealed.
    assert await seal_legacy_consent_tokens(rows.session) == LegacySeal(found=0, sealed=0)

  async def test_writes_nothing_when_every_row_is_sealed(self, rows: Rows) -> None:
    consent = await rows.add(seal_consent_token(JWT), seal_consent_token(REFRESH))
    before = await rows.row(consent)
    assert await seal_legacy_consent_tokens(rows.session) == LegacySeal(found=0, sealed=0)
    assert await rows.row(consent) == before

  async def test_leaves_a_row_a_concurrent_refresh_rotated_for_the_next_run(self, rows: Rows, monkeypatch: pytest.MonkeyPatch) -> None:
    rotated, other = await rows.add(), await rows.add(provider="visma")
    reseal = consent_tokens.reseal_consent_tokens

    async def after_a_rotation(session: AsyncSession, consent_id: str, tokens: dict[str, Any]) -> str | None:
      if consent_id == rotated:
        await session.execute(text("UPDATE provider_consent_tokens SET access_token = 'rotated' WHERE consent_id = :c"), {"c": rotated})
      return await reseal(session, consent_id, tokens)

    monkeypatch.setattr(consent_tokens, "reseal_consent_tokens", after_a_rotation)
    assert await seal_legacy_consent_tokens(rows.session) == LegacySeal(found=2, sealed=1)
    assert (await rows.row(rotated))["access_token"] == "rotated"
    assert await rows.opened(other) == (JWT, REFRESH)

  async def test_takes_at_most_one_batch_per_run(self, rows: Rows) -> None:
    # Found by the second read alone, which would take the batch past its size.
    await rows.add(seal_consent_token(BOKIO), provider="bokio")
    for provider in ("fortnox", "visma"):
      await rows.add(provider=provider)
    assert await seal_legacy_consent_tokens(rows.session, 2) == LegacySeal(found=2, sealed=2)
    assert await seal_legacy_consent_tokens(rows.session, 2) == LegacySeal(found=1, sealed=1)

  async def test_writes_nothing_without_the_key_and_says_how_many_rows_wait(self, rows: Rows, no_key: None) -> None:
    consent = await rows.add()
    before = await rows.row(consent)
    assert await seal_legacy_consent_tokens(rows.session) == LegacySeal(found=1, sealed=0)
    assert await rows.row(consent) == before

  async def test_skips_a_row_it_cannot_open_and_seals_the_rest(self, rows: Rows) -> None:
    broken, other = await rows.add(access="pct1:not-a-sealed-value"), await rows.add(provider="visma")
    assert await seal_legacy_consent_tokens(rows.session) == LegacySeal(found=2, sealed=1)
    assert (await rows.row(broken))["refresh_token"] == REFRESH
    assert await rows.opened(other) == (JWT, REFRESH)

  async def test_fails_the_run_on_a_read_error_without_naming_a_token(self, rows: Rows, lost: None) -> None:
    consent = await rows.add()
    with pytest.raises(RuntimeError, match="division by zero") as failed:
      await seal_legacy_consent_tokens(rows.session)
    assert JWT not in str(failed.value)
    assert (await rows.row(consent))["access_token"] == JWT
