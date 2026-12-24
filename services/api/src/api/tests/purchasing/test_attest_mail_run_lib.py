"""Port of src/lib/supplier-invoices/__tests__/attest-mail-run.test.ts (24 cases) against real rows. Anna and Bo attest,
Cilla registers (attest_fakes). Two cases are the TS's answer for a database without the tables, which the port leaves
out; the claim is one statement here, so the chunked-claim case is the claim failing as a whole."""

import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from api.accounts import ops
from api.accounts.ops import DbResult
from api.common.dates import add_days_iso, today_iso_stockholm
from api.mailer.send_attest_batch import AttestMailSendResult
from api.supplier_invoices import attest_batches, attest_mail_run
from api.supplier_invoices.attest_mail_run import (
  ATTEST_RUN_CLAIM_BUDGET_MS,
  ATTEST_RUN_SEND_BUDGET_MS,
  retry_unsent_attest_mails,
  run_attest_follow_ups,
  run_attest_request_round,
)
from api.tests.purchasing.attest_fakes import AttestCompany, make_attest_company
from api.tests.purchasing.si_fakes import put
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NOW = datetime.now(UTC)
TODAY = today_iso_stockholm(NOW)
LEASE = NOW + attest_batches.ATTEST_SEND_LEASE
LINK = re.compile(r"^https://byra\.accounted\.se/attest/lista/[A-Za-z0-9_-]{43}$")

type Outcomes = Callable[[str], str]


def ago(**kwargs: float) -> datetime:
  return NOW - timedelta(**kwargs)


def day(offset: int) -> str:
  return add_days_iso(TODAY, offset)


def clock_after(in_time: int, late: float) -> Callable[[], float]:
  """A wall clock that reads 0 for the first `in_time` reads and `late` after: the run's budget runs out on cue."""
  reads = 0

  def clock() -> float:
    nonlocal reads
    reads += 1
    return 0 if reads <= in_time else late

  return clock


class Mails:
  """The mails sent, and what the provider answers: `batch` and `notice` map an address to its outcome (or raise)."""

  def __init__(self) -> None:
    self.batches: list[dict[str, Any]] = []
    self.notices: list[dict[str, Any]] = []
    self.batch: Outcomes = lambda _email: "sent"
    self.notice: Outcomes = lambda _email: "sent"
    self.before_send: Callable[[], Awaitable[None]] | None = None

  async def send_batch(self, **call: Any) -> AttestMailSendResult:
    if self.before_send is not None:
      await self.before_send()
    self.batches.append(call)
    outcome: Any = self.batch(call["email"])
    return AttestMailSendResult(outcome=outcome)

  async def send_notice(self, **call: Any) -> AttestMailSendResult:
    self.notices.append(call)
    outcome: Any = self.notice(call["email"])
    return AttestMailSendResult(outcome=outcome)

  @property
  def addresses(self) -> list[str]:
    return sorted(call["email"] for call in self.batches)


@pytest.fixture
def mails(monkeypatch: pytest.MonkeyPatch) -> Mails:
  sent = Mails()

  async def base_url(_company_id: Any) -> str:
    return "https://byra.accounted.se/"

  monkeypatch.setattr(attest_mail_run, "send_attest_batch_mail", sent.send_batch)
  monkeypatch.setattr(attest_mail_run, "send_attest_notice_mail", sent.send_notice)
  monkeypatch.setattr(attest_mail_run, "get_base_url_for_company", base_url)
  return sent


@pytest_asyncio.fixture
async def books(session: AsyncSession, company: Any, user: Any, other_user: Any) -> AttestCompany:
  books = await make_attest_company(session, company, user, other_user)
  await books.policy()
  return books


def lose(monkeypatch: pytest.MonkeyPatch, module: Any, needle: str, *, land: bool = False) -> None:
  """Every write of `module` whose SQL has `needle` answers an error; with `land` it reached the database first."""
  real = getattr(module, "attempt", ops.attempt)

  async def attempt(session: AsyncSession, sql: str, params: Any = None) -> DbResult:
    if needle not in sql:
      return await real(session, sql, params)
    if land:
      await real(session, sql, params)
    return DbResult(rows=[], error=DBAPIError(sql, params, Exception("canceling statement due to statement timeout")))

  monkeypatch.setattr(module, "attempt", attempt)


class Books:
  """What the runs read and leave behind."""

  def __init__(self, books: AttestCompany) -> None:
    self.books, self.session = books, books.session

  async def queue(self, invoice_id: str, minutes: float = 30, **columns: Any) -> None:
    row = {"supplier_invoice_id": invoice_id, "company_id": self.books.id, "queued_at": ago(minutes=minutes), **columns}
    await put(self.session, "supplier_invoice_attest_mail_state", row)

  async def round(self) -> tuple[str, str, str]:
    """Two invoices from Möbelfirman and a later one from Konsultbolaget, all quiet."""
    first = await self.books.invoice(supplier="Möbelfirman AB", due_date=day(5), total=29625)
    second = await self.books.invoice(supplier="Möbelfirman AB", due_date=day(6), total=24375)
    third = await self.books.invoice(supplier="Konsultbolaget AB", due_date=day(19), total=11250)
    for invoice_id, minutes in ((first, 30), (second, 20), (third, 16)):
      await self.queue(invoice_id, minutes)
    return first, second, third

  async def rows(self, sql: str) -> list[dict[str, Any]]:
    return [dict(row) for row in (await self.session.execute(text(sql))).mappings()]

  async def state(self, column: str) -> list[datetime | None]:
    return [row["at"] for row in await self.rows(f"SELECT {column} AS at FROM supplier_invoice_attest_mail_state ORDER BY queued_at, supplier_invoice_id")]

  async def batches(self) -> dict[str, dict[str, Any]]:
    """The stored mails by attester; a lease reads None when free."""
    rows = await self.rows(
      """SELECT id, attester_user_id, kind, invoice_ids, token_hash, mail_sent_at, consumed_at, send_attempts, company_id,
                CASE WHEN isfinite(send_lease_until) THEN send_lease_until END AS lease FROM supplier_invoice_attest_batches"""
    )
    return {str(row["attester_user_id"]): row for row in rows}

  async def unsent(self, invoice_ids: list[str], **columns: Any) -> str:
    row = {
      "company_id": self.books.id,
      "attester_user_id": self.books.anna,
      "kind": "request",
      "invoice_ids": invoice_ids,
      "token_hash": "ab" * 32,
      "created_at": ago(hours=3),
      "expires_at": NOW + timedelta(days=6),
      "send_attempts": 2,
      "send_lease_until": ago(minutes=1),
      **columns,
    }
    return str((await put(self.session, "supplier_invoice_attest_batches", row))["id"])


@pytest.fixture
def db(books: AttestCompany) -> Books:
  return Books(books)


async def emails(books: AttestCompany, *users: str) -> list[str]:
  rows = (await books.session.execute(text("SELECT email FROM profiles WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": list(users)})).scalars()
  return sorted(rows)


class TestRequestRound:
  async def test_sends_each_attester_one_mail_with_every_invoice_once_the_company_is_quiet_for_15_minutes(
    self, session: AsyncSession, books: AttestCompany, db: Books, mails: Mails
  ) -> None:
    ids = await db.round()
    leases: list[Any] = []

    async def look() -> None:
      leases.append(sorted((row["mail_sent_at"] is not None, row["lease"]) for row in (await db.batches()).values()))

    mails.before_send = look
    result = await run_attest_request_round(session, now=NOW)
    assert result == {
      "skipped": None,
      "queued": 3,
      "companies": 1,
      "companies_deferred": 0,
      "invoices_asked": 3,
      "request_mails_sent": 2,
      "request_mails_failed": 0,
      "request_mails_unconfirmed": 0,
      "blocked_notices_sent": 0,
      "failed_companies": 0,
      "retry": {"unsent": 0, "resent": 0, "retired": 0, "failed": 0},
    }
    assert mails.addresses == await emails(books, books.anna, books.bo)
    for call in mails.batches:
      data = call["data"]
      assert data.kind == "request"
      assert [i.supplier_name for i in data.invoices] == ["Möbelfirman AB", "Möbelfirman AB", "Konsultbolaget AB"]
      assert data.registered_by == "Cilla"
      assert LINK.match(data.url)
    assert await db.state("asked_at") == [NOW] * 3
    # Both mails were stored, leased to this run, before the first was sent.
    assert leases[0] == [(False, LEASE), (True, None)]
    stored = await db.batches()
    assert set(stored) == {books.anna, books.bo}
    for row in stored.values():
      assert (row["company_id"], row["kind"], [str(i) for i in row["invoice_ids"]]) == (books.id, "request", list(ids))
      assert (row["mail_sent_at"], row["lease"], row["consumed_at"]) == (NOW, None, None)
      assert re.match(r"^[0-9a-f]{64}$", row["token_hash"])
      assert not any(row["token_hash"] in call["data"].url for call in mails.batches)

  async def test_waits_while_the_company_is_still_registering(self, session: AsyncSession, db: Books, mails: Mails) -> None:
    await db.round()
    await db.queue(await db.books.invoice(), 5)
    result = await run_attest_request_round(session, now=NOW)
    assert (result["queued"], result["companies"], result["companies_deferred"]) == (4, 0, 0)
    assert mails.batches == []
    assert await db.state("asked_at") == [None] * 4

  async def test_marks_each_mail_sent_before_handing_it_to_the_provider(self, session: AsyncSession, db: Books, mails: Mails) -> None:
    await db.round()
    marks: list[int] = []

    async def look() -> None:
      marks.append(sum(row["mail_sent_at"] == NOW for row in (await db.batches()).values()))

    mails.before_send = look
    await run_attest_request_round(session, now=NOW)
    assert marks == [1, 2]

  async def test_records_a_mail_that_may_have_gone_out_as_sent(self, session: AsyncSession, db: Books, mails: Mails) -> None:
    await db.round()
    mails.batch = lambda _email: "unknown"
    result = await run_attest_request_round(session, now=NOW)
    assert (result["request_mails_sent"], result["request_mails_failed"]) == (2, 0)
    assert all(row["mail_sent_at"] == NOW and row["lease"] is None for row in (await db.batches()).values())

  async def test_gives_a_refused_mail_its_lease_back_and_still_mails_the_other_attesters(
    self, session: AsyncSession, books: AttestCompany, db: Books, mails: Mails
  ) -> None:
    await db.round()
    [anna] = await emails(books, books.anna)
    mails.batch = lambda email: "refused" if email == anna else "sent"
    result = await run_attest_request_round(session, now=NOW)
    assert (result["request_mails_sent"], result["request_mails_failed"]) == (1, 1)
    stored = await db.batches()
    assert (stored[books.anna]["mail_sent_at"], stored[books.anna]["lease"]) == (None, NOW + timedelta(minutes=5))
    assert (stored[books.bo]["mail_sent_at"], stored[books.bo]["lease"]) == (NOW, None)

  async def test_a_failure_after_the_mail_was_taken_keeps_it_marked_sent(self, session: AsyncSession, books: AttestCompany, db: Books, mails: Mails) -> None:
    await db.round()
    [anna] = await emails(books, books.anna)

    def outcome(email: str) -> str:
      if email == anna:
        raise RuntimeError("render failed")
      return "sent"

    mails.batch = outcome
    result = await run_attest_request_round(session, now=NOW)
    assert [result[key] for key in ("request_mails_sent", "request_mails_failed", "request_mails_unconfirmed", "failed_companies")] == [1, 0, 1, 0]
    assert all(row["mail_sent_at"] == NOW for row in (await db.batches()).values())
    assert mails.addresses == await emails(books, books.anna, books.bo)

  async def test_retires_a_link_whose_mail_can_never_go_here(self, session: AsyncSession, db: Books, mails: Mails) -> None:
    await db.round()
    mails.batch = lambda _email: "unavailable"
    result = await run_attest_request_round(session, now=NOW)
    assert (result["request_mails_sent"], result["request_mails_failed"]) == (0, 0)
    assert all((row["consumed_at"], row["lease"]) == (NOW, None) for row in (await db.batches()).values())

  async def test_reads_every_decision_so_a_long_trail_keeps_its_latest_rejection(
    self, session: AsyncSession, books: AttestCompany, db: Books, mails: Mails
  ) -> None:
    first, second, third = await db.round()
    trail = [("approved", ago(hours=n + 1)) for n in range(3)] + [("rejected", ago(minutes=30))]
    for decision, at in trail:
      row = {"company_id": books.id, "supplier_invoice_id": first, "user_id": books.anna, "decision": decision, "decided_at": at, "source": "app"}
      await put(session, "supplier_invoice_attestations", row | ({"comment": "Fel belopp"} if decision == "rejected" else {}))
    await run_attest_request_round(session, now=NOW)
    assert all([str(i) for i in row["invoice_ids"]] == [second, third] for row in (await db.batches()).values())

  async def test_puts_the_claimed_rows_back_when_the_round_cannot_be_stored(
    self, session: AsyncSession, db: Books, mails: Mails, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await db.round()
    lose(monkeypatch, attest_batches, "INSERT INTO supplier_invoice_attest_batches")
    result = await run_attest_request_round(session, now=NOW)
    assert (result["invoices_asked"], result["request_mails_sent"], result["failed_companies"]) == (0, 0, 1)
    assert await db.state("asked_at") == [None] * 3
    assert mails.batches == []

  async def test_retires_whatever_a_failed_insert_wrote_before_giving_the_claims_back(
    self, session: AsyncSession, db: Books, mails: Mails, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await db.round()
    lose(monkeypatch, attest_batches, "INSERT INTO supplier_invoice_attest_batches", land=True)
    result = await run_attest_request_round(session, now=NOW)
    assert (result["invoices_asked"], result["failed_companies"]) == (0, 1)
    stored = await db.batches()
    assert len(stored) == 2
    assert all((row["consumed_at"], row["lease"], row["mail_sent_at"]) == (NOW, None, None) for row in stored.values())
    assert await db.state("asked_at") == [None] * 3

  async def test_keeps_the_claims_when_the_failed_insert_cannot_be_retired(
    self, session: AsyncSession, db: Books, mails: Mails, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await db.round()
    lose(monkeypatch, attest_batches, "INSERT INTO supplier_invoice_attest_batches", land=True)
    lose(monkeypatch, attest_batches, "UPDATE supplier_invoice_attest_batches")
    result = await run_attest_request_round(session, now=NOW)
    assert result["failed_companies"] == 1
    assert await db.state("asked_at") == [NOW] * 3
    assert mails.batches == []

  async def test_a_failed_claim_leaves_the_round_queued(self, session: AsyncSession, db: Books, mails: Mails, monkeypatch: pytest.MonkeyPatch) -> None:
    await db.round()
    lose(monkeypatch, attest_mail_run, "SET asked_at = :at")
    result = await run_attest_request_round(session, now=NOW)
    assert (result["invoices_asked"], result["failed_companies"]) == (0, 1)
    assert await db.state("asked_at") == [None] * 3

  async def test_a_row_another_run_claimed_is_not_claimed_again(self, session: AsyncSession, books: AttestCompany, db: Books) -> None:
    first, second = await books.invoice(), await books.invoice()
    await db.queue(first, asked_at=ago(minutes=1))
    await db.queue(second)
    assert await attest_mail_run._claim(session, str(books.id), [first, second], "asked_at", NOW) == [second]

  async def test_spreads_the_tries_of_a_refused_mail_the_first_waits_5_minutes(self, session: AsyncSession, db: Books, mails: Mails) -> None:
    await db.round()
    mails.batch = lambda _email: "refused"
    await run_attest_request_round(session, now=NOW)
    assert [(row["mail_sent_at"], row["lease"]) for row in (await db.batches()).values()] == [(None, NOW + timedelta(minutes=5))] * 2

  async def _blocked(self, books: AttestCompany, db: Books) -> None:
    await books.policy([books.anna])
    await db.queue(await books.invoice(registrant=books.anna), 20)

  async def test_claims_no_notice_once_the_run_is_out_of_time(self, session: AsyncSession, books: AttestCompany, db: Books, mails: Mails) -> None:
    await self._blocked(books, db)
    result = await run_attest_request_round(session, now=NOW, clock=clock_after(2, ATTEST_RUN_SEND_BUDGET_MS))
    assert (result["invoices_asked"], result["blocked_notices_sent"]) == (1, 0)
    assert (await db.state("asked_at"), await db.state("blocked_told_at")) == ([NOW], [None])
    assert mails.notices == []

  async def test_takes_no_new_company_once_the_run_is_out_of_time(self, session: AsyncSession, db: Books, mails: Mails) -> None:
    await db.round()
    result = await run_attest_request_round(session, now=NOW, clock=clock_after(1, ATTEST_RUN_CLAIM_BUDGET_MS))
    assert (result["companies"], result["companies_deferred"], result["invoices_asked"]) == (0, 1, 0)
    assert await db.state("asked_at") == [None] * 3
    assert await db.batches() == {}

  async def test_starts_no_send_past_the_send_budget(self, session: AsyncSession, db: Books, mails: Mails) -> None:
    await db.round()
    result = await run_attest_request_round(session, now=NOW, clock=clock_after(2, ATTEST_RUN_SEND_BUDGET_MS))
    assert (result["companies"], result["request_mails_sent"], result["request_mails_failed"]) == (1, 0, 2)
    assert mails.batches == []
    assert [(row["mail_sent_at"], row["lease"], row["consumed_at"]) for row in (await db.batches()).values()] == [(None, None, None)] * 2

  @pytest.mark.parametrize(("outcome", "sent", "told"), [("sent", 1, NOW), ("unknown", 1, NOW), ("refused", 0, None)])
  async def test_tells_the_registrant_instead_when_nobody_can_attest(
    self, session: AsyncSession, books: AttestCompany, db: Books, mails: Mails, outcome: str, sent: int, told: datetime | None
  ) -> None:
    await self._blocked(books, db)
    mails.notice = lambda _email: outcome
    result = await run_attest_request_round(session, now=NOW)
    assert (result["invoices_asked"], result["request_mails_sent"], result["blocked_notices_sent"]) == (1, 0, sent)
    assert mails.batches == []
    [notice] = mails.notices
    assert [notice["email"]] == await emails(books, books.anna)
    assert (notice["data"].kind, notice["data"].url, notice["data"].reason) == ("blocked", "https://byra.accounted.se/settings/attest", "registrant")
    assert (await db.state("asked_at"), await db.state("blocked_told_at")) == ([NOW], [told])


class TestRetry:
  async def _two(self, books: AttestCompany) -> list[str]:
    attested = {"approved_at": ago(hours=1), "status": "approved"}
    return [await books.invoice(), await books.invoice(**attested)]

  async def test_tries_the_same_row_again_with_a_rotated_token(self, session: AsyncSession, books: AttestCompany, db: Books, mails: Mails) -> None:
    ids = await self._two(books)
    batch_id = await db.unsent(ids)
    result = await run_attest_request_round(session, now=NOW)
    assert result["retry"] == {"unsent": 1, "resent": 1, "retired": 0, "failed": 0}
    [row] = (await db.batches()).values()
    assert (str(row["id"]), [str(i) for i in row["invoice_ids"]], row["send_attempts"]) == (batch_id, ids[:1], 3)
    assert row["token_hash"] != "ab" * 32
    assert (row["mail_sent_at"], row["lease"]) == (NOW, None)
    assert mails.addresses == await emails(books, books.anna)

  @pytest.mark.parametrize(
    "columns",
    [
      {"created_at": ago(hours=24, minutes=1)},
      {"send_attempts": 6},
      {"send_lease_until": NOW + timedelta(minutes=1)},
      {"mail_sent_at": ago(hours=1)},
      {"consumed_at": ago(hours=1)},
    ],
  )
  async def test_takes_only_free_unsent_rows_under_six_tries_of_the_last_day(
    self, session: AsyncSession, books: AttestCompany, db: Books, mails: Mails, columns: dict[str, Any]
  ) -> None:
    await db.unsent([await books.invoice()], **columns)
    assert await retry_unsent_attest_mails(session, now=NOW) == {"unsent": 0, "resent": 0, "retired": 0, "failed": 0}
    assert mails.batches == []

  async def test_holds_the_next_try_off_by_the_backoff_of_the_try_that_was_refused(
    self, session: AsyncSession, books: AttestCompany, db: Books, mails: Mails
  ) -> None:
    await db.unsent([await books.invoice()])
    mails.batch = lambda _email: "refused"
    result = await run_attest_request_round(session, now=NOW)
    assert result["retry"] == {"unsent": 1, "resent": 0, "retired": 0, "failed": 1}
    [row] = (await db.batches()).values()
    assert (row["send_attempts"], row["mail_sent_at"], row["lease"]) == (3, None, NOW + timedelta(hours=2))

  async def test_takes_no_try_once_the_run_is_out_of_time(self, session: AsyncSession, books: AttestCompany, db: Books, mails: Mails) -> None:
    await db.unsent([await books.invoice()])
    result = await run_attest_request_round(session, now=NOW, clock=clock_after(2, ATTEST_RUN_SEND_BUDGET_MS))
    assert result["retry"] == {"unsent": 1, "resent": 0, "retired": 0, "failed": 0}
    [row] = (await db.batches()).values()
    assert (row["send_attempts"], row["token_hash"]) == (2, "ab" * 32)
    assert mails.batches == []

  async def test_sends_nothing_when_another_run_took_the_try_first(
    self, session: AsyncSession, books: AttestCompany, db: Books, mails: Mails, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await db.unsent([await books.invoice()])
    real = attest_mail_run.load_attest_audience

    async def overtaken(*args: Any) -> Any:
      await session.execute(text("UPDATE supplier_invoice_attest_batches SET send_attempts = 3, send_lease_until = :at"), {"at": LEASE})
      return await real(*args)

    monkeypatch.setattr(attest_mail_run, "load_attest_audience", overtaken)
    result = await run_attest_request_round(session, now=NOW)
    assert result["retry"] == {"unsent": 1, "resent": 0, "retired": 0, "failed": 1}
    assert mails.batches == []

  async def test_retires_the_row_when_nothing_it_listed_waits_on_the_attester_any_more(
    self, session: AsyncSession, books: AttestCompany, db: Books, mails: Mails
  ) -> None:
    ids = await self._two(books)
    await db.unsent([ids[1]])
    result = await run_attest_request_round(session, now=NOW)
    assert result["retry"] == {"unsent": 1, "resent": 0, "retired": 1, "failed": 0}
    [row] = (await db.batches()).values()
    assert (row["consumed_at"], row["mail_sent_at"], row["send_attempts"]) == (NOW, None, 2)
    assert mails.batches == []

  async def test_retires_the_row_of_an_attester_who_switched_the_mail_off(self, session: AsyncSession, books: AttestCompany, db: Books, mails: Mails) -> None:
    await db.unsent([await books.invoice()])
    await put(session, "notification_settings", {"user_id": books.anna, "attest_request_email_enabled": False})
    assert (await retry_unsent_attest_mails(session, now=NOW))["retired"] == 1
    assert mails.batches == []


class TestFollowUps:
  async def _soon_and_late(self, books: AttestCompany, db: Books) -> tuple[str, str]:
    soon = await books.invoice(due_date=day(3))
    late = await books.invoice(due_date=day(-6), status="overdue")
    for invoice_id, queued in ((soon, 20), (late, 19)):
      await db.queue(invoice_id, queued, asked_at=ago(days=11))
    return soon, late

  async def test_reminds_the_attesters_and_tells_the_registrant_once(self, session: AsyncSession, books: AttestCompany, db: Books, mails: Mails) -> None:
    soon, _ = await self._soon_and_late(books, db)
    result = await run_attest_follow_ups(session, now=NOW)
    assert result == {
      "skipped": None,
      "waiting": 2,
      "companies_deferred": 0,
      "reminder_mails_sent": 2,
      "reminder_mails_failed": 0,
      "reminder_mails_unconfirmed": 0,
      "overdue_notices_sent": 1,
      "blocked_notices_sent": 0,
      "failed_companies": 0,
    }
    assert mails.addresses == await emails(books, books.anna, books.bo)
    assert all(call["data"].kind == "reminder" and [i.due_date for i in call["data"].invoices] == [day(3)] for call in mails.batches)
    assert all((row["kind"], [str(i) for i in row["invoice_ids"]]) == ("reminder", [soon]) for row in (await db.batches()).values())
    [notice] = mails.notices
    assert [notice["email"]] == await emails(books, books.cilla)
    assert (notice["data"].kind, notice["data"].url) == ("overdue", "https://byra.accounted.se/supplier-invoices?tab=registered")
    assert (await db.state("reminded_early_at"), await db.state("overdue_told_at")) == ([NOW, None], [None, NOW])

    again = await run_attest_follow_ups(session, now=NOW)
    assert (again["waiting"], again["reminder_mails_sent"], again["overdue_notices_sent"]) == (2, 0, 0)

  async def test_reads_only_invoices_that_still_wait_for_attest(self, session: AsyncSession, books: AttestCompany, db: Books, mails: Mails) -> None:
    await db.queue(await books.invoice(due_date=day(3), approved_at=ago(days=1), status="approved"), asked_at=ago(days=11))
    await db.queue(await books.invoice(due_date=day(-1), approved_at=ago(days=1), status="overdue"), asked_at=ago(days=11))
    await db.queue(await books.invoice(due_date=day(3)))
    assert (await run_attest_follow_ups(session, now=NOW))["waiting"] == 0

  async def test_gives_every_reminder_slot_it_took_back_when_a_later_claim_fails(
    self, session: AsyncSession, books: AttestCompany, db: Books, mails: Mails, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    for due in (3, 1):
      await db.queue(await books.invoice(due_date=day(due)), asked_at=ago(days=11))
    lose(monkeypatch, attest_mail_run, "SET reminded_last_at = :at")
    result = await run_attest_follow_ups(session, now=NOW)
    assert (result["failed_companies"], result["reminder_mails_sent"]) == (1, 0)
    assert (await db.state("reminded_early_at"), await db.state("reminded_last_at")) == ([None, None], [None, None])
    assert mails.batches == []

  async def test_gives_a_refused_notice_back_and_a_refused_reminder_back_for_the_request_job(
    self, session: AsyncSession, books: AttestCompany, db: Books, mails: Mails
  ) -> None:
    await self._soon_and_late(books, db)
    mails.batch = mails.notice = lambda _email: "refused"
    result = await run_attest_follow_ups(session, now=NOW)
    assert (result["reminder_mails_sent"], result["reminder_mails_failed"], result["overdue_notices_sent"]) == (0, 2, 0)
    # The reminder slot stays used: its stored mails are tried again by the request job.
    assert (await db.state("reminded_early_at"), await db.state("overdue_told_at")) == ([NOW, None], [None, None])
    assert [(row["mail_sent_at"], row["lease"]) for row in (await db.batches()).values()] == [(None, NOW + timedelta(minutes=5))] * 2
