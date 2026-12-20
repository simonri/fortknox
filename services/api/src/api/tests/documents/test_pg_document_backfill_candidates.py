"""Port of tests/pg/document-backfill-candidates.pg.test.ts, against api.documents.repository's ports of
document_backfill_candidates, document_retry_candidates and note_document_read_unavailable.

They hand the read backfill only rows its stamp can land on: unread, not a structured archive, not on an entry in a
closed or locked period (enforce_period_lock_documents refuses the update), not the archived source of a migration
reset. Before them, a refused row stayed the newest unread and was read again every run.

Nor a document the job queue is still going to read (20261112152731): its read job is running, or queued or failed
with attempts left. The hold ends when the queue has not acted for an hour. Nor a document whose last reading got no
answer, until its wait is over: note_document_read_unavailable counts those, once per wait, and sets the wait. A
document given up on stays unread and is taken again daily.

Every test runs in its own rolled-back transaction, so the TS's rolledBack() and seeded() wrappers are the session
itself, and `now()` is the transaction's. The shipped bodies of 20261112152731, 20261123004000 and 20261126000300 are
copied below (the TS read them from its migrations, which Fortknox does not carry). The plan test EXPLAINs the
repository's statement, which is what the TS read through auto_explain inside the function.

Not here: "is for the service role only" (EXECUTE grants; no roles or grants under PLAN 4.1 step 4, and the ports are
Python functions only the crons call).
"""

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.documents.repository import BACKFILL_CANDIDATES_SQL, document_backfill_candidates, document_retry_candidates, note_document_read_unavailable
from api.tests.fixtures.pg import Seeded, insert_company, insert_posted_journal_entry, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FUTURE = datetime.now(UTC) + timedelta(days=1)  # ours sort first, whatever else the database holds
PAST = datetime(2000, 1, 1, tzinfo=UTC)  # gated rows retry oldest stamp first: ours lead that list too


async def insert_document(
  session: AsyncSession,
  s: Seeded,
  *,
  mime: str | None = "application/pdf",
  entry_id: UUID | None = None,
  read_at: datetime | None = None,
  read_error: str | None = None,
  retry_after: datetime | None = None,
  created_at: datetime = FUTURE,
) -> UUID:
  document_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO document_attachments
        (id, user_id, company_id, file_name, mime_type, file_size_bytes, storage_path, sha256_hash, upload_source,
         journal_entry_id, pages_read_at, read_error, read_retry_after, created_at)
      VALUES (:id, :u, :c, 'underlag.pdf', :mime, 1024, :path, :sha, 'file_upload', :je, :read_at, :read_error, :retry_after, :created_at)
    """),
    {
      "id": document_id,
      "u": s.user_id,
      "c": s.company_id,
      "mime": mime,
      "path": f"documents/{s.company_id}/{document_id}.pdf",
      "sha": uuid4().hex.ljust(64, "0"),
      "je": entry_id,
      "read_at": read_at,
      "read_error": read_error,
      "retry_after": retry_after,
      "created_at": created_at,
    },
  )
  return document_id


async def insert_job(
  session: AsyncSession, company_id: UUID, document_id: UUID, kind: str, status: str, attempts: int | None = None, ago: str | None = None
) -> None:
  """A job due (and, running, locked) `ago` an interval ago, or tomorrow when None."""
  when = f"now() - interval '{ago}'" if ago else "now() + interval '1 day'"
  await session.execute(
    text(f"""
      INSERT INTO document_jobs (company_id, document_id, kind, status, attempts, locked_at, run_after)
      VALUES (:c, :d, :k, :s, :a, CASE WHEN :s = 'running' THEN {when} END, {when})
    """),
    {"c": company_id, "d": document_id, "k": kind, "s": status, "a": attempts if attempts is not None else (0 if status == "queued" else 1)},
  )


@pytest_asyncio.fixture
async def ids(session: AsyncSession) -> dict[str, UUID]:
  ids: dict[str, UUID] = {}
  open_ = await seed_company(session)
  ids["unread"] = await insert_document(session, open_)
  ids["json"] = await insert_document(session, open_, mime="application/json")
  ids["read"] = await insert_document(session, open_, read_at=datetime.now(UTC))
  open_entry = await insert_posted_journal_entry(session, open_, voucher_number=1)
  ids["on_open_entry"] = await insert_document(session, open_, entry_id=open_entry)

  locked = await seed_company(session)
  locked_entry = await insert_posted_journal_entry(session, locked, voucher_number=1)
  ids["on_locked_entry"] = await insert_document(session, locked, entry_id=locked_entry)
  ids["gated_on_locked_entry"] = await insert_document(session, locked, entry_id=locked_entry, read_at=PAST, read_error="ai_gated")
  ids["gated_on_open_entry"] = await insert_document(session, open_, entry_id=open_entry, read_at=PAST, read_error="ai_gated")
  ids["read_fine"] = await insert_document(session, open_, read_at=PAST)
  await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": locked.fiscal_period_id})

  # Unread documents by the state of their read job, and one whose only job is another step.
  for status in ("queued", "running", "failed", "done"):
    ids[f"unread_job_{status}"] = await insert_document(session, open_)
    await insert_job(session, open_.company_id, ids[f"unread_job_{status}"], "read", status)
  # A read job that gave up: failed with no attempts left (max_attempts is 5).
  ids["unread_job_gave_up"] = await insert_document(session, open_)
  await insert_job(session, open_.company_id, ids["unread_job_gave_up"], "read", "failed", attempts=5)
  # Unread documents for the count of readings without an answer.
  ids["unanswered"] = await insert_document(session, open_)
  ids["unanswered_long_ago"] = await insert_document(session, open_)
  ids["unanswered_capped"] = await insert_document(session, open_, read_at=PAST, read_error="partial:budget")
  ids["unanswered_burst"] = await insert_document(session, open_)
  # Given up on: still unread (pages_read_at NULL), read_error says so.
  ids["gave_up"] = await insert_document(session, open_, read_error="read_failed: gave up")
  ids["unread_other_job"] = await insert_document(session, open_)
  await insert_job(session, open_.company_id, ids["unread_other_job"], "classify", "queued")
  # The same for a document capped at one page, which the retry pass reads again.
  for status in ("queued", "running", "failed", "done"):
    ids[f"capped_job_{status}"] = await insert_document(session, open_, read_at=PAST, read_error="partial:budget")
    await insert_job(session, open_.company_id, ids[f"capped_job_{status}"], "read", status)
  ids["capped_job_gave_up"] = await insert_document(session, open_, read_at=PAST, read_error="partial:budget")
  await insert_job(session, open_.company_id, ids["capped_job_gave_up"], "read", "failed", attempts=5)

  source = await seed_company(session)
  ids["reset_source"] = await insert_document(session, source)
  replacement = await insert_company(session, source.user_id)
  await session.execute(
    text("""
      INSERT INTO company_migration_resets (source_company_id, replacement_company_id, reason, confirmation_snapshot, source_counts)
      VALUES (:s, :r, 'owner confirmed archive and replace for the test', '{}', '{}')
    """),
    {"s": source.company_id, "r": replacement},
  )
  return ids


async def candidates(session: AsyncSession) -> set[str]:
  fetched = await document_backfill_candidates(session, 500)
  assert fetched.error is None
  return {r["id"] for r in fetched.rows}


async def retry_candidates(session: AsyncSession) -> set[str]:
  fetched = await document_retry_candidates(session, ["partial:budget"], 500)
  assert fetched.error is None
  return {r["id"] for r in fetched.rows}


# What api.documents.read.store passes (READ_RETRY_WAIT_MINUTES): the queue's outage backoff, then a day.
WAITS = [30, 60, 120, 240, 1440]


async def note(session: AsyncSession, document_id: UUID) -> dict[str, Any]:
  fetched = await note_document_read_unavailable(session, str(document_id), WAITS)
  assert fetched.error is None, fetched.error
  return {"failures": fetched.rows[0]["failures"], "counted": fetched.rows[0]["counted"]}


async def wait_minutes(session: AsyncSession, document_id: UUID) -> int:
  return int(
    (
      await session.execute(
        text("SELECT round(extract(epoch FROM (read_retry_after - now())) / 60) FROM document_attachments WHERE id = :id"), {"id": document_id}
      )
    ).scalar_one()
  )


async def wait_over(session: AsyncSession, document_id: UUID) -> None:
  """As if the wait were over: the next failure may count."""
  await session.execute(text("UPDATE document_attachments SET read_retry_after = now() - interval '1 minute' WHERE id = :id"), {"id": document_id})


class TestDocumentBackfillAndRetryCandidates:
  async def test_returns_unread_documents_on_an_open_entry_or_none(self, session: AsyncSession, ids: dict[str, UUID]) -> None:
    got = await candidates(session)
    assert str(ids["unread"]) in got
    assert str(ids["on_open_entry"]) in got

  async def test_leaves_out_what_is_read_what_is_never_read_and_what_the_stamp_could_not_land_on(self, session: AsyncSession, ids: dict[str, UUID]) -> None:
    got = await candidates(session)
    for name in ("read", "json", "on_locked_entry", "reset_source"):
      assert str(ids[name]) not in got, name

  async def test_agrees_with_the_trigger_the_stamp_on_a_locked_period_document_is_refused(self, session: AsyncSession, ids: dict[str, UUID]) -> None:
    async with refused(session, "locked/closed fiscal period"):
      await session.execute(text("UPDATE document_attachments SET pages_read_at = now() WHERE id = :id"), {"id": ids["on_locked_entry"]})

  async def test_retries_gated_documents_it_can_stamp_never_one_on_a_locked_period(self, session: AsyncSession, ids: dict[str, UUID]) -> None:
    fetched = await document_retry_candidates(session, ["ai_gated", "partial:ai_gated"], 500)
    assert fetched.error is None
    got = {r["id"] for r in fetched.rows}
    assert str(ids["gated_on_open_entry"]) in got
    assert str(ids["gated_on_locked_entry"]) not in got
    assert str(ids["read_fine"]) not in got

  async def test_leaves_an_unread_document_to_the_job_queue_while_the_queue_will_still_read_it(self, session: AsyncSession, ids: dict[str, UUID]) -> None:
    got = await candidates(session)
    assert str(ids["unread_job_queued"]) not in got
    assert str(ids["unread_job_running"]) not in got
    # Failed with attempts left: claim_document_jobs takes it again after its backoff, so the backfill reading it
    # meanwhile is the same read done twice.
    assert str(ids["unread_job_failed"]) not in got
    # A read job that gave up, or ended without a read, no longer holds the document: the backfill is what is left.
    assert str(ids["unread_job_gave_up"]) in got
    assert str(ids["unread_job_done"]) in got
    # Another step's job says nothing about the read.
    assert str(ids["unread_other_job"]) in got

  async def test_leaves_a_document_the_retry_pass_would_read_again_to_the_job_queue_the_same_way(self, session: AsyncSession, ids: dict[str, UUID]) -> None:
    got = await retry_candidates(session)
    assert str(ids["capped_job_queued"]) not in got
    assert str(ids["capped_job_running"]) not in got
    assert str(ids["capped_job_failed"]) not in got
    assert str(ids["capped_job_gave_up"]) in got
    assert str(ids["capped_job_done"]) in got

  async def test_stops_waiting_for_a_queue_that_is_not_draining(self, session: AsyncSession, ids: dict[str, UUID]) -> None:
    """A job due or locked more than an hour ago holds nothing."""
    held = [ids["unread_job_queued"], ids["unread_job_failed"], ids["capped_job_queued"], ids["capped_job_failed"]]
    running = [ids["unread_job_running"], ids["capped_job_running"]]

    async def shift(ago: str) -> None:
      await session.execute(
        text(f"UPDATE document_jobs SET run_after = now() - interval '{ago}' WHERE document_id = ANY(:ids) AND kind = 'read'"), {"ids": held}
      )
      await session.execute(
        text(f"UPDATE document_jobs SET locked_at = now() - interval '{ago}' WHERE document_id = ANY(:ids) AND kind = 'read'"), {"ids": running}
      )

    # Due 59 minutes ago: the worker may still be on its way.
    await shift("59 minutes")
    unread, capped = await candidates(session), await retry_candidates(session)
    for name in ("unread_job_queued", "unread_job_failed", "unread_job_running"):
      assert str(ids[name]) not in unread, name
    for name in ("capped_job_queued", "capped_job_failed", "capped_job_running"):
      assert str(ids[name]) not in capped, name

    # Due, or locked, 61 minutes ago: nobody is draining the queue, and the backfill is the reader that is left.
    await shift("61 minutes")
    unread, capped = await candidates(session), await retry_candidates(session)
    for name in ("unread_job_queued", "unread_job_failed", "unread_job_running"):
      assert str(ids[name]) in unread, name
    for name in ("capped_job_queued", "capped_job_failed", "capped_job_running"):
      assert str(ids[name]) in capped, name

  async def test_counts_the_readings_that_got_no_answer_each_once_its_wait_is_over(self, session: AsyncSession, ids: dict[str, UUID]) -> None:
    """...and sets the wait before the next."""
    assert str(ids["unanswered"]) in await candidates(session)
    seen: list[tuple[int, bool, int]] = []
    for i in range(6):
      if i > 0:
        await wait_over(session, ids["unanswered"])
      noted = await note(session, ids["unanswered"])
      seen.append((noted["failures"], noted["counted"], await wait_minutes(session, ids["unanswered"])))
    # 30 + 60 + 120 + 240 minutes before the fifth can count: 7.5 hours at the least. From the fifth on, a day.
    assert seen == [(1, True, 30), (2, True, 60), (3, True, 120), (4, True, 240), (5, True, 1440), (6, True, 1440)]

  async def test_does_not_count_a_failure_inside_the_wait(self, session: AsyncSession, ids: dict[str, UUID]) -> None:
    """Fast retries (the upload screen polls every 1.5 s) are one failure, not five."""
    assert await note(session, ids["unanswered_burst"]) == {"failures": 1, "counted": True}
    for _ in range(5):
      assert await note(session, ids["unanswered_burst"]) == {"failures": 1, "counted": False}
    # The wait stays what the counted failure set.
    assert await wait_minutes(session, ids["unanswered_burst"]) == 30

  async def test_keeps_a_document_out_of_the_backfill_until_its_wait_is_over_in_both_passes(self, session: AsyncSession, ids: dict[str, UUID]) -> None:
    await note(session, ids["unanswered"])
    await note(session, ids["unanswered_capped"])
    assert str(ids["unanswered"]) not in await candidates(session)
    assert str(ids["unanswered_capped"]) not in await retry_candidates(session)
    await wait_over(session, ids["unanswered"])
    await wait_over(session, ids["unanswered_capped"])
    assert str(ids["unanswered"]) in await candidates(session)
    assert str(ids["unanswered_capped"]) in await retry_candidates(session)

  async def test_takes_a_document_given_up_on_again_once_a_day(self, session: AsyncSession, ids: dict[str, UUID]) -> None:
    """It is still unread, and waits out its day."""
    await session.execute(
      text("UPDATE document_attachments SET read_failures = 5, read_retry_after = now() + interval '1 day' WHERE id = :id"), {"id": ids["gave_up"]}
    )
    assert str(ids["gave_up"]) not in await candidates(session)
    await wait_over(session, ids["gave_up"])
    assert str(ids["gave_up"]) in await candidates(session)
    # Its next failure counts, and waits another day.
    assert await note(session, ids["gave_up"]) == {"failures": 6, "counted": True}
    assert await wait_minutes(session, ids["gave_up"]) == 1440

  async def test_starts_the_count_again_when_the_last_wait_ended_more_than_a_day_ago(self, session: AsyncSession, ids: dict[str, UUID]) -> None:
    """A new episode, not the fifth try of an old one."""
    doc = ids["unanswered_long_ago"]
    await session.execute(text("UPDATE document_attachments SET read_failures = 4, read_retry_after = now() - interval '25 hours' WHERE id = :id"), {"id": doc})
    assert await note(session, doc) == {"failures": 1, "counted": True}
    # Within the day it goes on counting.
    await session.execute(text("UPDATE document_attachments SET read_failures = 4, read_retry_after = now() - interval '23 hours' WHERE id = :id"), {"id": doc})
    assert await note(session, doc) == {"failures": 5, "counted": True}

  async def test_counts_readings_in_a_row_a_document_stamped_after_its_last_unanswered_reading_starts_again(
    self, session: AsyncSession, ids: dict[str, UUID]
  ) -> None:
    doc = ids["unanswered_capped"]

    # Three unanswered readings, the last noted two hours ago (its wait, 120 minutes, just over); stamped long before.
    async def set_state(pages_read_at: datetime) -> None:
      await session.execute(
        text("UPDATE document_attachments SET read_failures = 3, read_retry_after = now() - interval '1 minute', pages_read_at = :at WHERE id = :id"),
        {"id": doc, "at": pages_read_at},
      )

    await set_state(PAST)
    assert await note(session, doc) == {"failures": 4, "counted": True}
    # Read after that last unanswered reading (a later pass got an answer): the row is broken.
    await set_state(datetime.now(UTC))
    assert await note(session, doc) == {"failures": 1, "counted": True}

  async def test_counts_nothing_for_a_document_on_a_locked_period(self, session: AsyncSession, ids: dict[str, UUID]) -> None:
    """The row refuses every update, and the backfill never takes it."""
    fetched = await note_document_read_unavailable(session, str(ids["on_locked_entry"]), WAITS)
    assert fetched.error is not None
    assert re.search(r"locked/closed fiscal period", fetched.error["message"])


# The shipped bodies the head function must answer like (the TS read them from its migrations), p_limit as :n.
SHIPPED_BODIES: dict[str, str] = {
  "20261112152731_document_read_candidates_skip_open_jobs.sql": """
    SELECT d.id, d.company_id, d.storage_path, d.mime_type, d.created_at,
           d.journal_entry_id, d.journal_entry_line_id, d.doc_type, d.pages_read_at, d.read_error
    FROM public.document_attachments d
    WHERE d.pages_read_at IS NULL
      AND (d.mime_type IS NULL OR d.mime_type NOT IN ('application/xml', 'text/xml', 'application/json'))
      AND NOT EXISTS (
        SELECT 1
        FROM public.journal_entries je
        JOIN public.fiscal_periods fp ON fp.id = je.fiscal_period_id
        WHERE je.id = d.journal_entry_id
          AND (fp.is_closed OR fp.locked_at IS NOT NULL)
      )
      AND NOT EXISTS (
        SELECT 1 FROM public.company_migration_resets r WHERE r.source_company_id = d.company_id
      )
      AND NOT EXISTS (
        SELECT 1
        FROM public.document_jobs j
        WHERE j.document_id = d.id
          AND j.kind = 'read'
          AND (
            (j.status = 'running' AND j.locked_at > now() - interval '1 hour')
            OR (j.status IN ('queued', 'failed') AND j.attempts < j.max_attempts AND j.run_after > now() - interval '1 hour')
          )
      )
      AND (d.read_retry_after IS NULL OR d.read_retry_after <= now())
    ORDER BY d.created_at DESC
    LIMIT greatest(0, least(coalesce(CAST(:n AS integer), 0), 500))
  """,
  "20261123004000_document_backfill_candidates_checks_once_per_call.sql": """
    SELECT d.id, d.company_id, d.storage_path, d.mime_type, d.created_at,
           d.journal_entry_id, d.journal_entry_line_id, d.doc_type, d.pages_read_at, d.read_error
    FROM public.document_attachments d
    WHERE d.pages_read_at IS NULL
      AND (d.mime_type IS NULL OR d.mime_type NOT IN ('application/xml', 'text/xml', 'application/json'))
      AND d.company_id NOT IN (SELECT r.source_company_id FROM public.company_migration_resets r)
      AND d.id NOT IN (
        SELECT j.document_id
        FROM public.document_jobs j
        WHERE j.kind = 'read'
          AND (
            (j.status = 'running' AND j.locked_at > now() - interval '1 hour')
            OR (j.status IN ('queued', 'failed') AND j.attempts < j.max_attempts AND j.run_after > now() - interval '1 hour')
          )
      )
      AND (d.read_retry_after IS NULL OR d.read_retry_after <= now())
      AND NOT coalesce(
        (SELECT je.fiscal_period_id FROM public.journal_entries je WHERE je.id = d.journal_entry_id)
          IN (SELECT fp.id FROM public.fiscal_periods fp WHERE fp.is_closed OR fp.locked_at IS NOT NULL),
        false
      )
    ORDER BY d.created_at DESC
    LIMIT greatest(0, least(coalesce(CAST(:n AS integer), 0), 500))
  """,
  "20261126000300_document_backfill_candidates_index_only.sql": """
    SELECT d.id, d.company_id, d.storage_path, d.mime_type, d.created_at,
           d.journal_entry_id, d.journal_entry_line_id, d.doc_type, d.pages_read_at, d.read_error
    FROM public.document_attachments d
    WHERE d.id = ANY (ARRAY(
      SELECT w.id
      FROM public.document_attachments w
      WHERE w.pages_read_at IS NULL
        AND (w.mime_type IS NULL OR w.mime_type NOT IN ('application/xml', 'text/xml', 'application/json'))
        AND w.company_id NOT IN (SELECT r.source_company_id FROM public.company_migration_resets r)
        AND w.id NOT IN (
          SELECT j.document_id
          FROM public.document_jobs j
          WHERE j.kind = 'read'
            AND (
              (j.status = 'running' AND j.locked_at > now() - interval '1 hour')
              OR (j.status IN ('queued', 'failed') AND j.attempts < j.max_attempts AND j.run_after > now() - interval '1 hour')
            )
        )
        AND (w.read_retry_after IS NULL OR w.read_retry_after <= now())
        AND NOT coalesce(
          coalesce(
            (SELECT je.fiscal_period_id FROM public.journal_entries je WHERE je.company_id = w.company_id AND je.id = w.journal_entry_id),
            (SELECT je.fiscal_period_id FROM public.journal_entries je WHERE je.id = w.journal_entry_id)
          ) IN (SELECT fp.id FROM public.fiscal_periods fp WHERE fp.is_closed OR fp.locked_at IS NOT NULL),
          false
        )
      ORDER BY w.created_at DESC
      LIMIT greatest(0, least(coalesce(CAST(:n AS integer), 0), 500))
    ))
    ORDER BY d.created_at DESC
  """,
}


async def seed_every_branch(session: AsyncSession) -> list[UUID]:
  """Seeds every branch and returns the ids, newest first. Two days ahead and a second apart: the rows lead every other
  row, and no two tie on created_at, so the order and the cut at the limit are the same whichever plan reads them."""
  open_ = await seed_company(session)
  open_entry = await insert_posted_journal_entry(session, open_, voucher_number=1)
  locked = await seed_company(session)
  locked_entry = await insert_posted_journal_entry(session, locked, voucher_number=1)
  closed = await seed_company(session)
  closed_entry = await insert_posted_journal_entry(session, closed, voucher_number=1)
  source = await seed_company(session)
  replacement = await insert_company(session, source.user_id)

  base = datetime.now(UTC) + timedelta(days=2)
  mine: list[UUID] = []

  async def doc(s: Seeded, **kwargs: Any) -> UUID:
    document_id = await insert_document(session, s, created_at=base - timedelta(seconds=len(mine)), **kwargs)
    mine.append(document_id)
    return document_id

  now = datetime.now(UTC)
  for round_ in range(3):
    await doc(open_)
    await doc(open_, entry_id=open_entry)
    await doc(open_, mime=None)
    for mime in ("application/json", "application/xml", "text/xml"):
      await doc(open_, mime=mime)
    await doc(open_, read_at=now)
    await doc(locked, entry_id=locked_entry)
    await doc(locked)
    await doc(closed, entry_id=closed_entry)
    await doc(source)
    await doc(open_, retry_after=now + timedelta(hours=1))
    await doc(open_, retry_after=now - timedelta(minutes=1))
    for status in ("queued", "running", "failed", "done"):
      for ago in (None, "59 minutes", "61 minutes"):
        held = await doc(open_, entry_id=open_entry if round_ == 1 else None)
        await insert_job(session, open_.company_id, held, "read", status, ago=ago)
    gave_up = await doc(open_)
    await insert_job(session, open_.company_id, gave_up, "read", "failed", attempts=5)
    other_step = await doc(open_)
    await insert_job(session, open_.company_id, other_step, "classify", "queued")
    held_on_locked = await doc(locked, entry_id=locked_entry)
    await insert_job(session, locked.company_id, held_on_locked, "read", "queued")
    # On another company's voucher: nothing in the schema forbids the link, so the period test still reads it.
    await doc(open_, entry_id=locked_entry)
    await doc(open_, entry_id=closed_entry)
    await doc(locked, entry_id=open_entry)

  # After the documents: the triggers refuse a document on a locked period or a reset company.
  await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": locked.fiscal_period_id})
  await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :id"), {"id": closed.fiscal_period_id})
  await session.execute(
    text("""
      INSERT INTO company_migration_resets (source_company_id, replacement_company_id, reason, confirmation_snapshot, source_counts)
      VALUES (:s, :r, 'owner confirmed archive and replace for the test', '{}', '{}')
    """),
    {"s": source.company_id, "r": replacement},
  )
  return mine


class TestDocumentBackfillCandidatesReadsEachCheckOncePerCall:
  """20261123004000 reads the small side of each check once per call (the held read jobs, the reset companies, the
  closed or locked periods) instead of probing it per document; 20261126000300 walks an index that holds every column
  the walk tests and reads the voucher's period from (company_id, id) INCLUDE (fiscal_period_id); 20261126010000 joins
  that voucher, so the planner prices the lookup for every document and takes the index. The answer must not move: the
  shipped bodies run next to the port on the same rows, in one statement so all see the same snapshot and now()."""

  async def test_answers_as_the_shipped_bodies_did_row_for_row_and_in_order_at_every_limit(self, session: AsyncSession) -> None:
    mine = await seed_every_branch(session)
    ours = {str(i) for i in mine}
    compared: list[tuple[str, int | None, list[str], list[str]]] = []
    for shipped, body in SHIPPED_BODIES.items():
      for limit in (None, -1, 0, 1, 2, 5, 9, 17, 40, 500, 501):
        row = (
          await session.execute(
            text(f"""
              SELECT
                (SELECT coalesce(array_agg(o.id ORDER BY o.created_at DESC), '{{}}') FROM ({body}) o) AS before,
                (SELECT coalesce(array_agg(f.id ORDER BY f.created_at DESC), '{{}}') FROM ({BACKFILL_CANDIDATES_SQL}) f) AS after
            """),
            {"n": limit},
          )
        ).one()
        compared.append((shipped, limit, [str(i) for i in row.before if str(i) in ours], [str(i) for i in row.after if str(i) in ours]))
    for shipped, limit, before, after in compared:
      assert after == before, f"{shipped}, limit {limit}"
    # The seed reaches every branch: some rows come back, and the limit cuts.
    everything = next(after for _, limit, _, after in compared if limit == 500)
    assert 17 < len(everything) < len(mine)

  async def test_reads_the_held_jobs_the_reset_companies_and_the_closed_periods_once_per_call(self, session: AsyncSession) -> None:
    """...and the voucher once per document it tests."""
    await seed_every_branch(session)
    # An autoanalyze of the still empty tables earlier in the run would plan a walk of the whole index instead.
    await session.execute(text("ANALYZE journal_entries, document_attachments"))
    # Production's join: a lookup per document. On these near-empty tables a hash of the vouchers or a scan of a whole
    # table costs the same as that, so they are priced out to show the shape production plans.
    for setting in ("enable_hashjoin", "enable_mergejoin", "enable_seqscan", "enable_bitmapscan"):
      await session.execute(text(f"SET LOCAL {setting} = off"))
    raw = (await session.execute(text(f"EXPLAIN (ANALYZE, FORMAT JSON) {BACKFILL_CANDIDATES_SQL}"), {"n": 500})).scalar_one()
    plan = (json.loads(raw) if isinstance(raw, str) else raw)[0]["Plan"]
    for setting in ("enable_hashjoin", "enable_mergejoin", "enable_seqscan", "enable_bitmapscan"):
      await session.execute(text(f"RESET {setting}"))

    scans: list[dict[str, Any]] = []

    def walk(node: dict[str, Any]) -> None:
      if node.get("Relation Name"):
        scans.append(node)
      for child in node.get("Plans", []):
        walk(child)

    walk(plan)

    def loops(relation: str) -> list[int]:
      return [s["Actual Loops"] for s in scans if s["Relation Name"] == relation]

    for relation in ("document_jobs", "company_migration_resets", "fiscal_periods"):
      assert loops(relation) == [1], relation
      assert next(s for s in scans if s["Relation Name"] == relation)["Parent Relationship"] == "SubPlan", relation
    # The voucher is read per document that passed the cheaper tests: joined by company and id for each of them, and by
    # primary key alone, in a subquery, only where the join found nothing (no voucher, or another company's).
    vouchers = [s for s in scans if s["Relation Name"] == "journal_entries"]
    by_company = [s for s in vouchers if re.search("company_id", f"{s.get('Index Cond', '')} {s.get('Filter', '')}")]
    assert len(vouchers) == 2
    assert len(by_company) == 1
    other = next(s for s in vouchers if s is not by_company[0])
    assert by_company[0]["Parent Relationship"] == "Inner"
    assert other["Parent Relationship"] == "SubPlan"
    assert by_company[0]["Actual Loops"] > 1
    assert other["Actual Loops"] < by_company[0]["Actual Loops"]
    # The walk is one scan, and so is the read of the rows it picked.
    assert loops("document_attachments") == [1, 1]
