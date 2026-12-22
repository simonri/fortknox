"""Port of src/lib/vendor-logos/__tests__/run.test.ts (11 cases), against real vendor_logos rows and local file storage in
place of the table-answering mock; the website fetch is faked as the TS faked it."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.companies import public_files
from api.models.platform import VendorLogoStatus
from api.models.user import User
from api.parties.vendor_logos import vendor_logo_urls
from api.parties.vendor_logos.fetch import FetchOutcome
from api.parties.vendor_logos.flag import vendor_logos_fetch_enabled
from api.parties.vendor_logos.image import NormalisedIcon
from api.parties.vendor_logos.run import FETCH_LIMIT, SessionMaker, run_vendor_logos
from api.parties.vendor_logos.schedule import DueLogo, next_state, storage_path_for
from api.settings import settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SHA = "b" * 64
NOW = datetime(2026, 10, 17, 12, tzinfo=UTC)
FOUND = FetchOutcome("found", icon=NormalisedIcon(png=b"png", sha256=SHA, width=180), source="apple-touch-icon")
MISSING = FetchOutcome("missing", "x")
BLOCKED = FetchOutcome("blocked", "http_403")
RETRY = FetchOutcome("retry", "timeout")


class TestNextState:
  row = DueLogo("loopia.se", VendorLogoStatus.PENDING, 0)
  kept = DueLogo("loopia.se", VendorLogoStatus.FOUND, 0)

  def test_stores_a_found_icon_by_its_hash_and_refreshes_it_after_a_year(self) -> None:
    assert next_state(self.row, FOUND, NOW) == {
      "status": "found",
      "storage_path": storage_path_for(SHA),
      "sha256": SHA,
      "source": "apple-touch-icon",
      "width": 180,
      "attempts": 0,
      "fetched_at": NOW,
      "next_attempt_at": NOW + timedelta(days=365),
    }

  def test_waits_30_days_on_missing_90_on_blocked_forever_on_excluded(self) -> None:
    missing, blocked, excluded = (next_state(self.row, outcome, NOW) for outcome in (MISSING, BLOCKED, FetchOutcome("excluded")))
    assert (missing.get("status"), missing["next_attempt_at"]) == ("missing", NOW + timedelta(days=30))
    assert (blocked.get("status"), blocked["next_attempt_at"]) == ("blocked", NOW + timedelta(days=90))
    assert (excluded.get("status"), excluded["next_attempt_at"]) == ("excluded", None)

  def test_retries_next_day_and_the_third_failure_moves_the_row_to_its_30_day_window(self) -> None:
    assert next_state(self.row, RETRY, NOW) == {"attempts": 1, "fetched_at": NOW, "next_attempt_at": NOW + timedelta(days=1)}
    third = next_state(DueLogo("loopia.se", VendorLogoStatus.PENDING, 2), RETRY, NOW)
    assert third == {"status": "missing", "attempts": 0, "fetched_at": NOW, "next_attempt_at": NOW + timedelta(days=30)}

  def test_never_throws_a_found_icon_away_when_a_refresh_fails(self) -> None:
    assert "status" not in next_state(self.kept, BLOCKED, NOW)
    assert "status" not in next_state(self.kept, MISSING, NOW)
    assert "status" not in next_state(DueLogo("loopia.se", VendorLogoStatus.FOUND, 2), RETRY, NOW)


@pytest.fixture
def sessions(session: AsyncSession) -> SessionMaker:
  """The test's session for every transaction of the run, one at a time; a failed one rolls back to its start."""
  lock = asyncio.Lock()

  @asynccontextmanager
  async def one_at_a_time() -> AsyncIterator[AsyncSession]:
    async with lock, session.begin_nested():
      yield session

  return one_at_a_time


@pytest_asyncio.fixture
async def logos(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
  """An empty vendor_logos table, and the logos bucket's folder."""
  monkeypatch.setattr(settings, "FILES_DIR", str(tmp_path))
  await session.execute(text("DELETE FROM vendor_logos"))
  return tmp_path / "logos"


async def queue(session: AsyncSession, *domains: str, at: datetime = NOW) -> None:
  await session.execute(text("INSERT INTO vendor_logos (domain, next_attempt_at) VALUES (:d, :at)"), [{"d": d, "at": at} for d in domains])


async def stored(session: AsyncSession) -> dict[str, Any]:
  rows = await session.execute(text("SELECT domain, status, storage_path, attempts, next_attempt_at FROM vendor_logos"))
  return {r["domain"]: dict(r) for r in rows.mappings()}


def answering(outcome: FetchOutcome) -> Callable[[str], Awaitable[FetchOutcome]]:
  async def fetch(_domain: str) -> FetchOutcome:
    return outcome

  return fetch


@pytest.mark.asyncio
class TestRunVendorLogos:
  async def test_fetches_the_due_domains_uploads_found_icons_by_hash_and_records_every_outcome(
    self, session: AsyncSession, sessions: SessionMaker, logos: Path
  ) -> None:
    await queue(session, "loopia.se", "dustin.se", "fortnox.se")
    await queue(session, "later.se", at=NOW + timedelta(seconds=1))
    asked: list[str] = []

    async def fetch(domain: str) -> FetchOutcome:
      asked.append(domain)
      return FOUND if domain == "loopia.se" else BLOCKED

    summary = await run_vendor_logos(sessions, collect=False, fetch_icon=fetch, now=lambda: NOW)

    assert summary == {
      "collected": 0,
      "queued": 0,
      "read": None,
      "due": 3,
      "found": 1,
      "missing": 0,
      "blocked": 1,
      "excluded": 1,
      "retry": 0,
      "failed": 0,
      "deferred": 0,
    }
    # An excluded domain is never handed to the fetcher.
    assert sorted(asked) == ["dustin.se", "loopia.se"]
    assert (logos / "vendor-icons" / f"{SHA}.png").read_bytes() == b"png"
    rows = await stored(session)
    assert {d: r["status"] for d, r in rows.items()} == {"loopia.se": "found", "dustin.se": "blocked", "fortnox.se": "excluded", "later.se": "pending"}
    assert rows["loopia.se"]["storage_path"] == f"vendor-icons/{SHA}.png"

  async def test_takes_at_most_50_due_rows_oldest_first_four_at_a_time(self, session: AsyncSession, sessions: SessionMaker, logos: Path) -> None:
    domains = [f"v{n:02}.se" for n in range(FETCH_LIMIT + 2)]
    for age, domain in enumerate(domains):
      await queue(session, domain, at=NOW - timedelta(minutes=age))
    asked: list[str] = []
    running = most = 0

    async def fetch(domain: str) -> FetchOutcome:
      nonlocal running, most
      asked.append(domain)
      running += 1
      most = max(most, running)
      await asyncio.sleep(0)
      running -= 1
      return MISSING

    summary = await run_vendor_logos(sessions, collect=False, fetch_icon=fetch, now=lambda: NOW)
    assert (summary["due"], summary["missing"], most) == (50, 50, 4)
    assert asked == domains[:1:-1]

  async def test_counts_a_failed_upload_as_an_attempt_not_a_found_icon(
    self, session: AsyncSession, sessions: SessionMaker, logos: Path, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def down(*_args: Any) -> None:
      raise RuntimeError("storage down")

    monkeypatch.setattr(public_files, "upload", down)
    await queue(session, "loopia.se")
    summary = await run_vendor_logos(sessions, collect=False, fetch_icon=answering(FOUND), now=lambda: NOW)
    assert (summary["found"], summary["failed"]) == (0, 1)
    row = (await stored(session))["loopia.se"]
    assert (row["status"], row["attempts"], row["next_attempt_at"]) == ("pending", 1, NOW + timedelta(days=1))

  async def test_a_refresh_that_fails_keeps_the_stored_file(self, session: AsyncSession, sessions: SessionMaker, logos: Path) -> None:
    await queue(session, "loopia.se")
    await run_vendor_logos(sessions, collect=False, fetch_icon=answering(FOUND), now=lambda: NOW)
    next_year = NOW + timedelta(days=366)
    summary = await run_vendor_logos(sessions, collect=False, fetch_icon=answering(BLOCKED), now=lambda: next_year)
    assert summary["blocked"] == 1
    row = (await stored(session))["loopia.se"]
    assert (row["status"], row["storage_path"], row["next_attempt_at"]) == ("found", storage_path_for(SHA), next_year + timedelta(days=90))

  async def test_stops_starting_new_domains_when_the_run_budget_is_spent(self, session: AsyncSession, sessions: SessionMaker, logos: Path) -> None:
    await queue(session, *(f"v{n}.se" for n in range(6)))
    clock = NOW

    async def fetch(_domain: str) -> FetchOutcome:
      nonlocal clock
      clock += timedelta(milliseconds=100_000)
      return MISSING

    summary = await run_vendor_logos(sessions, collect=False, fetch_icon=fetch, now=lambda: clock, concurrency=1, budget_ms=250_000)
    assert (summary["missing"], summary["deferred"]) == (3, 3)

  async def test_collects_domains_from_suppliers_documents_and_bank_texts_and_queues_the_new_ones(
    self, session: AsyncSession, sessions: SessionMaker, logos: Path, company: UUID, user: User
  ) -> None:
    ids = {"c": company, "u": user.id, "at": NOW}
    for statement in (
      """INSERT INTO suppliers (company_id, user_id, name, supplier_type, email, updated_at)
         VALUES (:c, :u, 'Acme Konsult AB', 'swedish_business', 'faktura@acme.se', :at)""",
      """INSERT INTO invoice_inbox_items (company_id, user_id, email_from, extracted_data, created_at)
         VALUES (:c, :u, 'Hallon <noreply@billogram.com>', '{"supplier": {"name": "Hallon"}}', :at)""",
      """INSERT INTO transactions (company_id, user_id, date, description, amount, currency)
         VALUES (:c, :u, CAST(:at AS timestamptz)::date, 'KORTKÖP ELEVENLABS.IO', -100, 'SEK'),
                (:c, :u, CAST(:at AS timestamptz)::date, 'KORTKÖP LOOPIA', -100, 'SEK')""",
    ):
      await session.execute(text(statement), ids)
    # A row the table already holds is left alone.
    await queue(session, "acme.se", at=NOW + timedelta(days=7))

    summary = await run_vendor_logos(sessions, collect=True, limit=0, fetch_icon=answering(FOUND), now=lambda: NOW)

    rows = await stored(session)
    assert {"acme.se", "hallon.se", "elevenlabs.io", "loopia.se"} <= rows.keys()
    assert not {"billogram.com", "skatteverket.se"} & rows.keys()
    assert rows["acme.se"]["next_attempt_at"] == NOW + timedelta(days=7)
    # A bank text is read only where a website could be written in it (window by window in test_vendor_logo_collect.py).
    assert summary["read"] == {"suppliers": 1, "documents": 1, "transactions": 1}
    assert summary["collected"] == summary["queued"] == len(rows)


@pytest.mark.asyncio
class TestVendorLogoUrls:
  async def test_answers_a_public_url_per_counterpart_with_a_found_icon(
    self, session: AsyncSession, sessions: SessionMaker, logos: Path, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "API_BASE_URL", "https://db.example")
    await queue(session, "loopia.se")
    await run_vendor_logos(sessions, collect=False, fetch_icon=answering(FOUND), now=lambda: NOW)
    await queue(session, "hallon.se")
    urls = await vendor_logo_urls(
      [
        {"key": "a", "name": "LOOPIA AB"},
        {"key": "b", "name": "Loopia", "emails": ["faktura@loopia.se"]},
        {"key": "c", "name": "Kalle Andersson"},
        {"key": "d", "name": "Hallon"},
      ],
      session=session,
    )
    url = f"https://db.example/storage/v1/object/public/logos/vendor-icons/{SHA}.png"
    assert urls == {"a": url, "b": url}

  async def test_reads_nothing_when_no_counterpart_resolves_and_no_logo_on_a_failed_read(
    self, session: AsyncSession, logos: Path, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    with monkeypatch.context() as patch:

      def unread(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("the table was read")

      patch.setattr(session, "execute", unread)
      assert await vendor_logo_urls([{"key": "a", "name": "Kalle Andersson"}], session=session) == {}

    await session.execute(text("ALTER TABLE vendor_logos RENAME TO vendor_logos_gone"))
    assert await vendor_logo_urls([{"key": "a", "name": "Hallon"}], session=session) == {}
    # The caller's transaction survives the failed read.
    assert (await session.execute(text("SELECT 1"))).scalar_one() == 1


class TestVendorLogosFetchEnabled:
  @pytest.mark.parametrize(("value", "on"), [("", False), ("false", False), ("true", True), ("1", True)])
  def test_is_off_unless_set_to_true_or_1(self, monkeypatch: pytest.MonkeyPatch, value: str, on: bool) -> None:
    monkeypatch.setattr(settings, "VENDOR_LOGOS_FETCH", value)
    assert vendor_logos_fetch_enabled() is on
