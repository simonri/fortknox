"""Port of src/lib/documents/__tests__/inbox-address.test.ts (11 cases). The address read runs against real
company_inboxes rows (the TS queued PostgREST answers and asserted the filters)."""

from typing import Any

import pytest
from api.documents import repository
from api.documents.inbox_address import inbox_address_carries_name, inbox_slug_for_name, resolve_inbox_address, tag_inbox_address
from api.settings import settings
from api.tests.documents.conftest import seed
from api.tests.fixtures.pg import Seeded
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def inbox(session: AsyncSession, seeded: Seeded, local_part: str, status: str = "active") -> None:
  await session.execute(text("DELETE FROM company_inboxes WHERE company_id = :c AND status = :s"), {"c": seeded.company_id, "s": status})
  await session.execute(
    text("INSERT INTO company_inboxes (company_id, local_part, slug_seed, status) VALUES (:c, :l, :l, :s)"),
    {"c": seeded.company_id, "l": local_part, "s": status},
  )


@pytest.mark.asyncio
class TestResolveInboxAddress:
  @pytest.fixture(autouse=True)
  def _domain(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "MAIL_INBOUND_DOMAIN", "in.example.test")

  async def test_composes_the_active_inbox_local_part_with_the_inbound_domain(self, session: AsyncSession, seeded: Seeded) -> None:
    await inbox(session, seeded, "acme-7f3k")
    other = await seed(session, name="Annat AB")
    await inbox(session, other, "annat-9x2q")
    assert await resolve_inbox_address(session, seeded.company_id) == "acme-7f3k@in.example.test"

  async def test_never_reads_a_retired_address(self, session: AsyncSession, seeded: Seeded) -> None:
    await session.execute(text("DELETE FROM company_inboxes WHERE company_id = :c"), {"c": seeded.company_id})
    await inbox(session, seeded, "gammal-1a2b", status="previous")
    assert await resolve_inbox_address(session, seeded.company_id) is None

  async def test_is_null_without_reading_when_the_install_has_no_inbound_mail_domain(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "MAIL_INBOUND_DOMAIN", "")
    calls: list[Any] = []

    async def counting(*args: Any, **kwargs: Any) -> Any:
      calls.append(args)
      raise AssertionError("read")

    monkeypatch.setattr(repository, "fetch", counting)
    assert await resolve_inbox_address(session, seeded.company_id) is None
    assert calls == []

  async def test_is_null_when_the_company_has_no_active_inbox(self, session: AsyncSession, seeded: Seeded) -> None:
    await session.execute(text("DELETE FROM company_inboxes WHERE company_id = :c"), {"c": seeded.company_id})
    assert await resolve_inbox_address(session, seeded.company_id) is None

  async def test_is_null_when_the_read_fails_so_the_read_it_rides_along_with_never_fails_on_it(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await inbox(session, seeded, "acme-7f3k")

    async def failing(*_args: Any, **_kwargs: Any) -> repository.Fetched:
      return repository.Fetched(rows=[], error={"message": "boom"})

    monkeypatch.setattr(repository, "fetch", failing)
    assert await resolve_inbox_address(session, seeded.company_id) is None

    async def throwing(*_args: Any, **_kwargs: Any) -> repository.Fetched:
      raise RuntimeError("network")

    monkeypatch.setattr(repository, "fetch", throwing)
    assert await resolve_inbox_address(session, seeded.company_id) is None


class TestInboxSlugForName:
  # Same results as public.generate_inbox_local_part() gives for these names (checked against the SQL by Accounted).
  def test_folds_swedish_vowels_and_accents_and_hyphenates_everything_else(self) -> None:
    assert inbox_slug_for_name("Test AB") == "test-ab"
    assert inbox_slug_for_name("Nordlig Öst AB") == "nordlig-ost-ab"
    assert inbox_slug_for_name("Åkeriet & Söner Handelsbolag") == "akeriet-soner-handelsbol"
    # ú is outside the SQL fold list, so it becomes a separator there too.
    assert inbox_slug_for_name("  --Café Ñandú!-- ") == "cafe-nand"

  def test_cuts_at_24_characters_without_a_trailing_hyphen(self) -> None:
    assert inbox_slug_for_name("Exempelbolaget Online Utbildning AB") == "exempelbolaget-online-ut"
    assert inbox_slug_for_name("abcdefghijklmnopqrstuvw xyz") == "abcdefghijklmnopqrstuvw"

  def test_is_company_when_nothing_is_left_of_the_name(self) -> None:
    assert inbox_slug_for_name("") == "company"
    assert inbox_slug_for_name(None) == "company"
    assert inbox_slug_for_name("!!!") == "company"


class TestInboxAddressCarriesName:
  def test_is_true_while_the_address_slugs_the_current_name(self) -> None:
    assert inbox_address_carries_name("test-ab-7f3k@in.example.test", "Test AB") is True
    assert inbox_address_carries_name("test-ab-7f3k+lev@in.example.test", "Test AB") is True
    assert inbox_address_carries_name("test-ab-7f3k", "Test AB") is True

  def test_is_false_after_a_rename(self) -> None:
    assert inbox_address_carries_name("exempelbolaget-online-ut-m4tz@in.example.test", "Nytt Namn AB") is False
    # A name that only grew a suffix is a rename too.
    assert inbox_address_carries_name("test-7f3k@in.example.test", "Test AB") is False


class TestTagInboxAddress:
  def test_puts_the_tag_between_the_local_part_and_the_domain(self) -> None:
    assert tag_inbox_address("acme-7f3k@in.example.test", "lev") == "acme-7f3k+lev@in.example.test"
    assert tag_inbox_address("acme-7f3k@in.example.test", "ver") == "acme-7f3k+ver@in.example.test"

  def test_returns_an_address_without_a_local_part_unchanged(self) -> None:
    assert tag_inbox_address("not-an-address", "lev") == "not-an-address"
    assert tag_inbox_address("@in.example.test", "lev") == "@in.example.test"
