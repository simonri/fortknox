"""The batched attest mail's link: port of src/lib/supplier-invoices/attest-batches.ts (ported early by
purchasing.api.07).

One mail to an attester lists every invoice waiting on them in one company, and its button opens /attest/lista/<token>,
where they approve them all or reject one, without logging in. The token is a credential like the single invoice's link
(attest_links.py), bound to one attester and to the invoices the mail listed. Unlike that link it is not spent by the
first decision: it works until every listed invoice is answered (or has left attest), and is then consumed. A rejection
by anyone after the mail went out closes that invoice for the link (attest_batch_route.py reads it).

One row per mail, stored and leased before the mail is sent (store_attest_batches). Right before the mail is handed to
the provider the row is marked sent (take_attest_batch_send), so a run that dies mid-send, or a send that may have gone
out, never leads to a second mail. Only a definite refusal clears the mark again (give_back_attest_batch), and a later run
tries the same row (lease_attest_batch_retry): one conditional update gives it a fresh token and a new lease, so a retry
and the old link never both exist. At most ATTEST_SEND_MAX_ATTEMPTS tries, within ATTEST_RESEND_WINDOW_MS of the first.

Each write is its caller's to commit: the runs (attest_mail_run.py) commit a mark before they hand the mail over. The
TS's fallbacks for a database without the tables are left out. `now` is an aware datetime.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.bookkeeping.rows import pg_row
from api.transactions.bank_feed_invites import generate_invite_token, hash_invite_token, is_valid_invite_token_format

ATTEST_BATCH_TTL_DAYS = 7
ATTEST_BATCH_MAX_INVOICES = 100
"""The most invoices one mail lists; a larger round goes out as several mails."""

ATTEST_SEND_LEASE = timedelta(minutes=15)
"""How long a run holds a mail it is sending; a lapsed lease means the run died."""
ATTEST_SEND_MAX_ATTEMPTS = 6
"""Tries at one mail, the first included: a mail the provider keeps refusing stops."""
ATTEST_RESEND_WINDOW = timedelta(hours=24)
"""A mail that would not go is tried again for this long after its row was stored."""
ATTEST_RETRY_BACKOFF = (timedelta(minutes=5), timedelta(minutes=30), timedelta(hours=2), timedelta(hours=6), timedelta(hours=12))
"""How long a refused mail waits before its next try, by the try that was refused: the tries spread over the day, so a
rate limit or a quota stop that lasts hours does not use them all up in half an hour."""

type AttestBatchKind = Literal["request", "reminder"]
type AttestBatchRow = dict[str, Any]
"""A supplier_invoice_attest_batches row, ids and times as texts (pg_row)."""


def _now(now: datetime | None) -> datetime:
  return now if now is not None else datetime.now(UTC)


def attest_batch_url(base_url: str, token: str) -> str:
  """The page the mail's button opens: `<base>/attest/lista/<token>`."""
  return f"{base_url.rstrip('/')}/attest/lista/{token}"


def attest_batch_expires_at(now: datetime) -> datetime:
  return now + timedelta(days=ATTEST_BATCH_TTL_DAYS)


def attest_retry_backoff(attempt_number: int) -> timedelta:
  """The wait after try `attempt_number` (1-based) was refused."""
  return ATTEST_RETRY_BACKOFF[min(max(attempt_number, 1), len(ATTEST_RETRY_BACKOFF)) - 1]


@dataclass(frozen=True, slots=True)
class AttestBatchIntent:
  """One mail to store: an attester and the invoices it lists."""

  attester_user_id: str
  kind: AttestBatchKind
  invoice_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class StoredAttestBatch:
  """A mail this run holds the lease on, with the clear token of its current try. Only the URL and the mail carry the
  token; never store or log it. `attempt` is which try this is (send_attempts): the first is 1."""

  batch_id: str
  attester_user_id: str
  kind: AttestBatchKind
  invoice_ids: tuple[str, ...]
  token: str
  expires_at: datetime
  lease_until: datetime
  attempt: int

  def __repr__(self) -> str:
    return f"StoredAttestBatch(batch_id={self.batch_id!r}, attempt={self.attempt})"


class AttestBatchStoreError(Exception):
  """Storing a round's links failed. `retired`: whatever the insert may have written is retired by token hash, so none of
  it can be sent and the caller may give its claims back. Not retired: the caller keeps its claims, or the rows and a
  re-claimed round could both be mailed."""

  def __init__(self, *, retired: bool, reason: BaseException) -> None:
    super().__init__(f"Attest batches not stored{'' if retired else ', and not retired'}")
    self.retired = retired
    self.reason = reason


async def _write(session: AsyncSession, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
  result = await attempt(session, sql, params)
  if result.error is not None:
    raise result.error
  return result.rows


async def store_attest_batches(
  session: AsyncSession, company_id: UUID | str, intents: Sequence[AttestBatchIntent], *, now: datetime | None = None
) -> list[StoredAttestBatch]:
  """Store the links of one company's mails in ONE insert, leased to this run, before any of them is sent: either every
  mail of the round is on record (and one that does not go is tried again later) or none is, and nothing went out. On a
  failure it raises AttestBatchStoreError."""
  if not intents:
    return []
  at = _now(now)
  mails: list[tuple[AttestBatchIntent, tuple[str, ...], str, str]] = []
  for intent in intents:
    invoice_ids = tuple(dict.fromkeys(intent.invoice_ids))
    if not 1 <= len(invoice_ids) <= ATTEST_BATCH_MAX_INVOICES:
      raise ValueError(f"An attest batch lists 1 to {ATTEST_BATCH_MAX_INVOICES} invoices, not {len(invoice_ids)}")
    token, token_hash = generate_invite_token()
    mails.append((intent, invoice_ids, token, token_hash))
  expires_at, lease = attest_batch_expires_at(at), at + ATTEST_SEND_LEASE
  params: dict[str, Any] = {"c": str(company_id), "expires": expires_at, "lease": lease}
  values = []
  for n, (intent, invoice_ids, _, token_hash) in enumerate(mails):
    values.append(f"(CAST(:c AS uuid), CAST(:a{n} AS uuid), :k{n}, CAST(:i{n} AS uuid[]), :h{n}, :expires, :lease)")
    params |= {f"a{n}": intent.attester_user_id, f"k{n}": intent.kind, f"i{n}": list(invoice_ids), f"h{n}": token_hash}
  stored = await attempt(
    session,
    f"""INSERT INTO supplier_invoice_attest_batches (company_id, attester_user_id, kind, invoice_ids, token_hash, expires_at, send_lease_until)
        VALUES {", ".join(values)} RETURNING id, token_hash""",
    params,
  )
  id_by_hash = {row["token_hash"]: str(row["id"]) for row in stored.rows}
  if stored.error is not None or any(token_hash not in id_by_hash for *_, token_hash in mails):
    # The insert may have landed with its answer lost: retire whatever it wrote before anyone gives the claims back.
    retired = await attempt(
      session,
      """UPDATE supplier_invoice_attest_batches SET consumed_at = :now, send_lease_until = '-infinity'
          WHERE token_hash = ANY(:hashes) AND mail_sent_at IS NULL""",
      {"now": at, "hashes": [token_hash for *_, token_hash in mails]},
    )
    raise AttestBatchStoreError(retired=retired.error is None, reason=stored.error or RuntimeError("Attest batch not stored"))
  return [
    StoredAttestBatch(id_by_hash[token_hash], intent.attester_user_id, intent.kind, invoice_ids, token, expires_at, lease, 1)
    for intent, invoice_ids, token, token_hash in mails
  ]


# Unsent, unretired, free (no run holds it, or its lease lapsed) and still at the try the caller read.
_FREE_UNSENT = """id = CAST(:id AS uuid) AND send_attempts = :attempts AND mail_sent_at IS NULL AND consumed_at IS NULL AND send_lease_until < :now"""


async def lease_attest_batch_retry(
  session: AsyncSession, row: AttestBatchRow, invoice_ids: Sequence[str], *, now: datetime | None = None
) -> StoredAttestBatch | None:
  """The next try at an unsent mail, in ONE conditional update: a fresh token (the old one stops working), a new expiry,
  the invoices still waiting and a lease. None when another run got there first: two runs never try the same mail."""
  at = _now(now)
  token, token_hash = generate_invite_token()
  expires_at, lease = attest_batch_expires_at(at), at + ATTEST_SEND_LEASE
  taken = await _write(
    session,
    f"""UPDATE supplier_invoice_attest_batches
           SET token_hash = :hash, expires_at = :expires, invoice_ids = CAST(:ids AS uuid[]), send_attempts = send_attempts + 1, send_lease_until = :lease
         WHERE {_FREE_UNSENT} RETURNING id""",
    {"hash": token_hash, "expires": expires_at, "ids": list(invoice_ids), "lease": lease, "id": row["id"], "attempts": row["send_attempts"], "now": at},
  )
  if not taken:
    return None
  return StoredAttestBatch(row["id"], row["attester_user_id"], row["kind"], tuple(invoice_ids), token, expires_at, lease, row["send_attempts"] + 1)


async def retire_unsent_attest_batch(session: AsyncSession, row: AttestBatchRow, *, now: datetime | None = None) -> bool:
  """Retire an unsent mail nothing is left to send for (every invoice it listed was answered or left attest), under the
  same conditions as a retry. True when this call retired it."""
  retired = await _write(
    session,
    f"UPDATE supplier_invoice_attest_batches SET consumed_at = :now WHERE {_FREE_UNSENT} RETURNING id",
    {"id": row["id"], "attempts": row["send_attempts"], "now": _now(now)},
  )
  return bool(retired)


async def take_attest_batch_send(session: AsyncSession, mail: StoredAttestBatch, *, now: datetime | None = None) -> datetime | None:
  """Take the send of a mail this run holds the lease on: mark it sent BEFORE it is handed to the provider, so a run that
  dies mid-send never sends it twice. The mark (the time written) when this call took it; None when the lease lapsed and
  another run took the row."""
  mark = _now(now)
  taken = await _write(
    session,
    """UPDATE supplier_invoice_attest_batches SET mail_sent_at = :mark, send_lease_until = '-infinity'
        WHERE id = CAST(:id AS uuid) AND send_lease_until = :lease AND mail_sent_at IS NULL AND consumed_at IS NULL RETURNING id""",
    {"mark": mark, "id": mail.batch_id, "lease": mail.lease_until},
  )
  return mark if taken else None


async def give_back_attest_batch(session: AsyncSession, mail: StoredAttestBatch, mark: datetime | None, *, now: datetime | None = None) -> None:
  """Give a mail back for a later try: one the provider certainly refused (taken under `mark`: the mark is cleared and the
  row waits out a backoff that grows with each try), or one this run did not get to (still leased: the lease is given up
  and the next run may try it at once)."""
  if mark is not None:
    await _write(
      session,
      """UPDATE supplier_invoice_attest_batches SET mail_sent_at = NULL, send_lease_until = :not_before
          WHERE id = CAST(:id AS uuid) AND mail_sent_at = :mark""",
      {"not_before": _now(now) + attest_retry_backoff(mail.attempt), "id": mail.batch_id, "mark": mark},
    )
    return
  await _write(
    session,
    """UPDATE supplier_invoice_attest_batches SET send_lease_until = '-infinity'
        WHERE id = CAST(:id AS uuid) AND send_lease_until = :lease AND mail_sent_at IS NULL""",
    {"id": mail.batch_id, "lease": mail.lease_until},
  )


async def retire_held_attest_batch(session: AsyncSession, mail: StoredAttestBatch, *, now: datetime | None = None) -> None:
  """Retire a mail this run holds that can never go: no mail service, no address, nothing left to list."""
  await _write(
    session,
    "UPDATE supplier_invoice_attest_batches SET consumed_at = :now, send_lease_until = '-infinity' WHERE id = CAST(:id AS uuid)",
    {"now": _now(now), "id": mail.batch_id},
  )


type TokenRefusal = Literal["invalid_format", "not_found", "expired", "consumed"]


async def resolve_token_row(session: AsyncSession, table: str, columns: str, token: str, now: datetime | None = None) -> dict[str, Any] | TokenRefusal:
  """The row a clear token names, or why it opens nothing. The token is the only guard: strict hash equality, then expiry
  and use. Never log the token."""
  if not is_valid_invite_token_format(token):
    return "invalid_format"
  rows = await _write(session, f"SELECT {columns} FROM {table} WHERE token_hash = :hash", {"hash": hash_invite_token(token)})
  if not rows:
    return "not_found"
  if rows[0]["expires_at"] <= _now(now):
    return "expired"
  if rows[0]["consumed_at"] is not None:
    return "consumed"
  return pg_row(rows[0])


_BATCH_COLUMNS = "id, company_id, attester_user_id, kind, invoice_ids, expires_at, mail_sent_at, consumed_at, created_at"


async def resolve_attest_batch(session: AsyncSession, token: str, *, now: datetime | None = None) -> AttestBatchRow | TokenRefusal:
  """The batch a clear token from the public surface opens, or why not."""
  row = await resolve_token_row(session, "supplier_invoice_attest_batches", _BATCH_COLUMNS, token, now)
  return row if isinstance(row, str) else {**row, "invoice_ids": [str(i) for i in row["invoice_ids"]]}


async def consume_attest_batch(session: AsyncSession, batch_id: str) -> None:
  """Every listed invoice is answered (or left attest): the link has done its work."""
  await _write(
    session,
    "UPDATE supplier_invoice_attest_batches SET consumed_at = clock_timestamp() WHERE id = CAST(:id AS uuid) AND consumed_at IS NULL",
    {"id": batch_id},
  )


async def queue_attest_request(session: AsyncSession, company_id: UUID | str, invoice_id: str) -> None:
  """Put a registered invoice in the queue the request job reads. Queuing the same invoice twice keeps the first row."""
  await _write(
    session,
    """INSERT INTO supplier_invoice_attest_mail_state (supplier_invoice_id, company_id) VALUES (CAST(:id AS uuid), CAST(:c AS uuid))
       ON CONFLICT (supplier_invoice_id) DO NOTHING""",
    {"id": invoice_id, "c": str(company_id)},
  )


async def requeue_attest_request(session: AsyncSession, company_id: UUID | str, invoice_id: str) -> None:
  """Put an invoice back in the request job's queue as if it were registered now: its förattest is complete (#192), so
  the attesters are asked next, in a round of their own, and reminded as if asked for the first time. What the
  registrant was told stays told."""
  await _write(
    session,
    """INSERT INTO supplier_invoice_attest_mail_state (supplier_invoice_id, company_id, queued_at)
       VALUES (CAST(:id AS uuid), CAST(:c AS uuid), clock_timestamp())
       ON CONFLICT (supplier_invoice_id) DO UPDATE
          SET company_id = excluded.company_id, queued_at = excluded.queued_at, asked_at = NULL, reminded_early_at = NULL, reminded_last_at = NULL""",
    {"id": invoice_id, "c": str(company_id)},
  )
