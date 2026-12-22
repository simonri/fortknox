"""Port of tests/pg/booking-review-rules.pg.test.ts: hard blocks on booking (accounted#130 step 2, migration
20261031150000) against the real schema:

  1. booking_review_rules: written only by save_booking_review_rule and archive_booking_review_rule, by an owner or
     admin from a signed-in session, each change in audit_log; versioned (a new version supersedes the old), archived
     rather than deleted, never changed in place; read by the company's members only.
  2. The matching agrees with src/lib/booking-review/match.ts: the VAT classes a verifikat's lines carry, and the
     counterparty identity.
  3. commit_journal_entry refuses a bank-row draft a rule matches unless a person commits it from a review
     (commit_reviewed_journal_entry, which stamps it in the same transaction): an API key, a bulk accept and a
     person's plain commit are refused before a voucher number is drawn. Each criterion (counterparty, amount from,
     accounts, VAT) matches on its own; a draft no rule matches commits as before.
  4. Storno and import drafts are never matched, whatever their lines.
  5. With any booking_review limit in company_attest_limits, the reviewer needs one that covers the bank amount.

The three RPCs and the two matching helpers are python_service; the RPCs are stubs in api.bookkeeping.booking_review
until bookkeeping.api.13 ports src/lib/booking-review, so every case that saves a rule is needs_stub. The others run
today: the immutability trigger (booking_review_rules_immutable, kept SQL), with its rows written directly where the TS
saved and archived them through the stubs; the members' read, through the CompanyScoped hook (company_scope, PLAN 4.2);
the matching helpers; the commit gate with a rule and a stamp written directly; and the commit of a company without
rules. In section 2 both sides are one Python function, so each helper is held to the values Accounted's SQL
answers (the TS's expected classes; for grant_counterparty_key, the keys Accounted's SQL function gives the samples).

A step "as" a person is `as_user` (their signed-in session); the connection's own role and the service role are both
the user-less server path. A refused step runs in a savepoint, so the test goes on and reads what was (not) written.
Dropped under PLAN 4.1 step 4: the direct-write and grant halves of the members' read case (table and function grants
to anon, authenticated and service_role; no roles or grants in Fortknox).
"""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.booking_review import (
  archive_booking_review_rule,
  commit_reviewed_journal_entry,
  grant_counterparty_key,
  save_booking_review_rule,
  vat_classes_from_lines,
)
from api.bookkeeping.journal_rpc import commit_journal_entry
from api.companies.scoping import company_scope
from api.models.platform import BookingReviewRule
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, refused, scalar, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NEEDS_RULES = pytest.mark.needs_stub("api.bookkeeping.booking_review (save/archive_booking_review_rule, commit_reviewed_journal_entry)")

DATE = date(2026, 6, 1)
SERVICE = "service"

type Line = dict[str, Any]

# A 1 250 kr purchase from the bank at 25 % moms.
PURCHASE_25: list[Line] = [
  {"account_number": "6540", "debit_amount": 1000, "credit_amount": 0},
  {"account_number": "2641", "debit_amount": 250, "credit_amount": 0},
  {"account_number": "1930", "debit_amount": 0, "credit_amount": 1250},
]


@dataclass(frozen=True, slots=True)
class World:
  owner_id: UUID
  admin_id: UUID
  member_id: UUID
  viewer_id: UUID
  company_id: UUID
  fiscal_period_id: UUID


@dataclass(slots=True)
class Step:
  result: Any = None
  error: BaseException | None = None

  @property
  def code(self) -> str | None:
    return getattr(self.error, "code", None) or getattr(self.error, "sqlstate", None)

  @property
  def message(self) -> str:
    return str(getattr(self.error, "message", None) or self.error)


@pytest_asyncio.fixture
async def w(session: AsyncSession) -> World:
  seeded = await seed_company(session)
  admin_id, member_id, viewer_id = await insert_user(session), await insert_user(session), await insert_user(session)
  await insert_company_member(session, seeded.company_id, admin_id, "admin")
  await insert_company_member(session, seeded.company_id, member_id, "member")
  await insert_company_member(session, seeded.company_id, viewer_id, "viewer")
  return World(seeded.user_id, admin_id, member_id, viewer_id, seeded.company_id, seeded.fiscal_period_id)


async def step(session: AsyncSession, w: World, as_: UUID | str | None, fn: Callable[[], Awaitable[Any]]) -> Step:
  """One call in its own savepoint: as a person's signed-in session (a user id), or on the user-less server path
  (None, the connection's own role, or SERVICE, the service role). A refusal rolls back to the savepoint."""
  try:
    async with session.begin_nested():
      if isinstance(as_, UUID):
        async with as_user(session, as_, w.company_id):
          return Step(await fn())
      return Step(await fn())
  except Exception as error:
    return Step(error=error)


def save(session: AsyncSession, w: World, **args: Any) -> Callable[[], Awaitable[Any]]:
  return lambda: save_booking_review_rule(
    session,
    w.company_id,
    args.get("accounts"),
    args.get("counterparty"),
    args.get("amount_from"),
    args.get("vat"),
    args.get("note"),
    args.get("supersedes"),
  )


async def save_rule(session: AsyncSession, w: World, **args: Any) -> dict[str, Any]:
  """A rule saved by the owner; raises when the save is refused."""
  saved = await step(session, w, w.owner_id, save(session, w, **args))
  if saved.error is not None:
    raise AssertionError(f"save_booking_review_rule refused: {saved.message}")
  return saved.result


def archive(session: AsyncSession, w: World, rule_id: Any) -> Callable[[], Awaitable[Any]]:
  return lambda: archive_booking_review_rule(session, w.company_id, rule_id)


def reviewed(session: AsyncSession, w: World, entry_id: UUID, reviewer_id: UUID | None) -> Callable[[], Awaitable[Any]]:
  return lambda: commit_reviewed_journal_entry(session, w.company_id, entry_id, reviewer_id)


async def commit_as(session: AsyncSession, w: World, entry_id: UUID, actor_type: str | None, method: str | None, as_: UUID | None = None) -> Step:
  """commit_journal_entry as the application calls it, with the actor and method of the door."""

  async def call() -> Any:
    commit = lambda: commit_journal_entry(session, w.company_id, entry_id, method)  # noqa: E731
    return await (run_with_actor(CommitActor(type=actor_type), commit) if actor_type else commit())  # type: ignore[arg-type]

  return await step(session, w, as_, call)


async def insert_tx(session: AsyncSession, w: World, *, merchant: str | None = "Spotify AB", description: str = "SPOTIFY AB", amount: int = -1250) -> UUID:
  tx_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO transactions (id, company_id, user_id, currency, amount, date, description, merchant_name, category)
      VALUES (:id, :c, :u, 'SEK', :amount, :date, :description, :merchant, 'uncategorized')
    """),
    {"id": tx_id, "c": w.company_id, "u": w.owner_id, "amount": amount, "date": DATE, "description": description, "merchant": merchant},
  )
  return tx_id


async def bank_draft(session: AsyncSession, w: World, *, source_type: str = "bank_transaction", lines: list[Line] | None = None, amount: int = -1250) -> UUID:
  """A draft booking a bank row: the row has no cash account and the company none either, so its settlement ledger is
  1930 (guard_bank_booking_context's fallback), which the lines credit for a withdrawal."""
  tx_id = await insert_tx(session, w, amount=amount)
  entry_id = uuid4()
  context = [
    {"transaction_id": str(tx_id), "cash_account_id": None, "settlement_account": "1930", "date": DATE.isoformat(), "amount": amount, "currency": "SEK"}
  ]
  batch = None
  if source_type == "import":
    batch = await scalar(
      session,
      """
      INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status)
      VALUES (:c, :u, 'pg-booking-review.se', md5(gen_random_uuid()::text), 4, 'completed') RETURNING id
      """,
      c=w.company_id,
      u=w.owner_id,
    )
  await session.execute(
    text("""
      INSERT INTO journal_entries (id, company_id, user_id, fiscal_period_id, voucher_number, entry_date, description,
                                   source_type, source_id, status, bank_booking_context,
                                   import_batch_id, source_ordinal, source_content_hash)
      VALUES (:id, :c, :u, :fp, 0, :date, 'PG booking review', :st, :sid, 'draft', CAST(:ctx AS jsonb),
              CAST(:batch AS uuid), CASE WHEN CAST(:batch AS uuid) IS NOT NULL THEN 0 END,
              CASE WHEN CAST(:batch AS uuid) IS NOT NULL THEN repeat('a', 64) END)
    """),
    {
      "id": entry_id,
      "c": w.company_id,
      "u": w.owner_id,
      "fp": w.fiscal_period_id,
      "date": DATE,
      "st": source_type,
      "sid": tx_id if source_type == "bank_transaction" else None,
      "ctx": json.dumps(context),
      "batch": batch,
    },
  )
  for line in lines if lines is not None else PURCHASE_25:
    await session.execute(
      text("INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:e, :a, :d, :c)"),
      {"e": entry_id, "a": line["account_number"], "d": line["debit_amount"], "c": line["credit_amount"]},
    )
  return entry_id


async def entry_state(session: AsyncSession, entry_id: UUID) -> dict[str, Any]:
  row = await session.execute(text("SELECT status, voucher_number, commit_method, committed_actor_type FROM journal_entries WHERE id = :id"), {"id": entry_id})
  return dict(row.mappings().one())


async def sequences(session: AsyncSession, w: World) -> int:
  return await scalar(session, "SELECT coalesce(sum(last_number), 0)::int FROM voucher_sequences WHERE company_id = :c", c=w.company_id)


async def stamp(session: AsyncSession, entry_id: UUID) -> dict[str, Any] | None:
  row = await session.execute(text("SELECT reviewed_by, amount_sek, limit_sek, rules FROM booking_review_stamps WHERE journal_entry_id = :e"), {"e": entry_id})
  found = row.mappings().one_or_none()
  return dict(found) if found is not None else None


def expect_refused(result: Step, prefix: str, code: str | None = None) -> None:
  assert result.error is not None, f"expected {prefix}"
  assert result.message.startswith(prefix), result.message
  if code:
    assert result.code == code


def posted_number(result: Step) -> int:
  assert result.error is None, result.message
  return int(result.result["voucher_number"])


async def insert_rule(session: AsyncSession, w: World, accounts: list[str], *, revoked: bool = False) -> UUID:
  """A rule row written directly (the trigger allows any INSERT): the immutability cases' stand-in for a save."""
  rule_id = uuid4()
  return await scalar(
    session,
    """
    INSERT INTO booking_review_rules (company_id, rule_id, version, accounts, created_by, revoked_at, revoked_by, revoked_reason)
    VALUES (:c, :r, 1, :accounts, :u, CASE WHEN :revoked THEN now() END, CASE WHEN :revoked THEN CAST(:u AS uuid) END,
            CASE WHEN :revoked THEN 'archived' END)
    RETURNING id
    """,
    c=w.company_id,
    r=rule_id,
    accounts=accounts,
    u=w.owner_id,
    revoked=revoked,
  )


# 1. The table and its writers


class TestBookingReviewRulesWrittenByAnOwnerOrAdminThroughTheFunctionsOnly:
  @NEEDS_RULES
  async def test_saves_a_rule_as_the_owner_and_as_an_admin_normalised_with_an_audit_row(self, session: AsyncSession, w: World) -> None:
    result = await step(
      session,
      w,
      w.owner_id,
      save(session, w, accounts=["6540", "5410", "6540"], counterparty="  Spotify AB ", amount_from=1000, vat="standard_25", note="Kontrollant"),
    )
    assert result.error is None
    saved = result.result
    assert saved["ok"] is True and saved["version"] == 1 and saved["superseded_id"] is None
    assert str(saved["rule_id"]) == str(saved["id"])

    row = (await session.execute(select(BookingReviewRule).where(BookingReviewRule.id == saved["id"]))).scalar_one()
    assert row.company_id == w.company_id
    assert row.accounts == ["5410", "6540"]
    assert row.counterparty_key == "spotify"
    assert row.counterparty_label == "Spotify AB"
    assert row.vat_treatment == "standard_25"
    assert row.note == "Kontrollant"
    assert row.created_by == w.owner_id
    assert row.revoked_at is None
    assert row.amount_from_sek == Decimal(1000)

    audit = await session.execute(
      text("SELECT action, user_id, actor_type FROM audit_log WHERE table_name = 'booking_review_rules' AND record_id = :r"), {"r": saved["id"]}
    )
    assert [tuple(r) for r in audit] == [("INSERT", w.owner_id, "user")]

    by_admin = await step(session, w, w.admin_id, save(session, w, vat="reverse_charge"))
    assert by_admin.error is None
    assert by_admin.result["ok"] is True and by_admin.result["version"] == 1

  @NEEDS_RULES
  async def test_refuses_a_member_a_viewer_a_call_without_a_session_and_the_service_role(self, session: AsyncSession, w: World) -> None:
    for as_ in (w.member_id, w.viewer_id):
      expect_refused(await step(session, w, as_, save(session, w, vat="none")), "BOOKING_REVIEW_RULE_FORBIDDEN", "42501")
    # The connection's own role, no session: no user.
    expect_refused(await step(session, w, None, save(session, w, vat="none")), "BOOKING_REVIEW_RULE_FORBIDDEN", "42501")
    # The service role carries no session either: refused.
    service = await step(session, w, SERVICE, save(session, w, vat="none"))
    assert service.code == "42501"
    assert await scalar(session, "SELECT count(*)::int FROM booking_review_rules WHERE company_id = :c", c=w.company_id) == 0

  @NEEDS_RULES
  @pytest.mark.parametrize(
    ("args", "prefix"),
    [
      pytest.param({}, "BOOKING_REVIEW_RULE_INVALID", id="no criterion"),
      pytest.param({"accounts": ["193"]}, "BOOKING_REVIEW_RULE_INVALID", id="an account that is not four digits"),
      pytest.param({"counterparty": "PAYPAL"}, "BOOKING_REVIEW_RULE_UNKNOWN_COUNTERPARTY", id="a counterparty that names no one"),
      pytest.param({"counterparty": "INTERNET BET 4"}, "BOOKING_REVIEW_RULE_UNKNOWN_COUNTERPARTY", id="a bank wording only"),
      pytest.param({"amount_from": 0}, "BOOKING_REVIEW_RULE_INVALID", id="a zero amount"),
      pytest.param({"vat": "zero"}, "BOOKING_REVIEW_RULE_INVALID", id="an unknown VAT treatment"),
    ],
  )
  async def test_refuses(self, session: AsyncSession, w: World, args: dict[str, Any], prefix: str) -> None:
    expect_refused(await step(session, w, w.owner_id, save(session, w, **args)), prefix, "22023")

  @NEEDS_RULES
  async def test_supersedes_a_rule_with_a_new_version_and_archives_a_rule_both_in_audit_log(self, session: AsyncSession, w: World) -> None:
    v1 = await save_rule(session, w, counterparty="Spotify AB")
    v2 = await save_rule(session, w, counterparty="Spotify AB", amount_from=500, supersedes=v1["rule_id"])
    assert str(v2["rule_id"]) == str(v1["rule_id"]) and v2["version"] == 2
    rows = await session.execute(
      text("SELECT version, revoked_reason, revoked_by, rule_id FROM booking_review_rules WHERE rule_id = :r ORDER BY version"),
      {"r": v1["rule_id"]},
    )
    assert [tuple(r) for r in rows] == [(1, "superseded", w.owner_id, UUID(str(v1["rule_id"]))), (2, None, None, UUID(str(v1["rule_id"])))]

    archived = await step(session, w, w.admin_id, archive(session, w, v1["rule_id"]))
    assert archived.error is None
    assert archived.result["ok"] is True and archived.result["version"] == 2 and str(archived.result["rule_id"]) == str(v1["rule_id"])
    after = (await session.execute(text("SELECT revoked_reason, revoked_by FROM booking_review_rules WHERE id = :id"), {"id": v2["id"]})).one()
    assert tuple(after) == ("archived", w.admin_id)

    # Nothing active is left to archive or supersede.
    expect_refused(await step(session, w, w.owner_id, archive(session, w, v1["rule_id"])), "BOOKING_REVIEW_RULE_NOT_FOUND", "P0002")
    expect_refused(await step(session, w, w.owner_id, save(session, w, vat="none", supersedes=v1["rule_id"])), "BOOKING_REVIEW_RULE_NOT_FOUND", "P0002")
    # A member may not archive.
    other = await save_rule(session, w, vat="none")
    expect_refused(await step(session, w, w.member_id, archive(session, w, other["rule_id"])), "BOOKING_REVIEW_RULE_FORBIDDEN", "42501")

    audit = await session.execute(
      text("""
        SELECT action, record_id FROM audit_log
        WHERE table_name = 'booking_review_rules' AND record_id = ANY (CAST(:ids AS uuid[])) ORDER BY created_at, id
      """),
      {"ids": [str(v1["id"]), str(v2["id"])]},
    )
    assert sorted(f"{a}:{'v1' if str(r) == str(v1['id']) else 'v2'}" for a, r in audit) == ["INSERT:v1", "INSERT:v2", "UPDATE:v1", "UPDATE:v2"]

  async def test_never_changes_a_rule_in_place_never_deletes_it_and_keeps_an_archive_final(self, session: AsyncSession, w: World) -> None:
    rule = await insert_rule(session, w, ["6540"])
    async with refused(session, match="never in place"):
      await session.execute(text("UPDATE booking_review_rules SET accounts = ARRAY['5410'] WHERE id = :id"), {"id": rule})
    async with refused(session, match="never deleted"):
      await session.execute(text("DELETE FROM booking_review_rules WHERE id = :id"), {"id": rule})
    # The TS archived through archive_booking_review_rule; its write is the revocation columns, which the trigger lets
    # through once.
    await session.execute(
      text("UPDATE booking_review_rules SET revoked_at = now(), revoked_by = :u, revoked_reason = 'archived' WHERE id = :id"),
      {"id": rule, "u": w.owner_id},
    )
    async with refused(session, match="stays archived"):
      await session.execute(text("UPDATE booking_review_rules SET revoked_at = NULL, revoked_reason = NULL WHERE id = :id"), {"id": rule})

  async def test_lets_members_read_their_own_company_rules_and_nobody_else(self, session: AsyncSession, w: World) -> None:
    rule = await insert_rule(session, w, ["6540"])
    outsider = await seed_company(session)
    # Added in the port: a rule of the outsider's own, so the scope has something of another company to hide.
    await session.execute(
      text("INSERT INTO booking_review_rules (company_id, rule_id, version, vat_treatment, created_by) VALUES (:c, gen_random_uuid(), 1, 'none', :u)"),
      {"c": outsider.company_id, "u": outsider.user_id},
    )

    async with company_scope(session, w.viewer_id, w.company_id):
      own = list((await session.execute(select(BookingReviewRule.id).where(BookingReviewRule.company_id == w.company_id))).scalars())
    assert own == [rule]
    async with company_scope(session, outsider.user_id, w.company_id):
      foreign = list((await session.execute(select(BookingReviewRule.id).where(BookingReviewRule.company_id == w.company_id))).scalars())
    assert foreign == []


# 2. The matching: Accounted's SQL and TypeScript agreed; the port is held to their answers.

VAT_CASES: list[tuple[str, list[Line], list[str]]] = [
  ("a 25 % purchase", PURCHASE_25, ["standard_25"]),
  (
    "a 12 % purchase",
    [
      {"account_number": "5800", "debit_amount": 892.86, "credit_amount": 0},
      {"account_number": "2641", "debit_amount": 107.14, "credit_amount": 0},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 1000},
    ],
    ["reduced_12"],
  ),
  (
    "a 6 % purchase",
    [
      {"account_number": "5800", "debit_amount": 943.4, "credit_amount": 0},
      {"account_number": "2641", "debit_amount": 56.6, "credit_amount": 0},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 1000},
    ],
    ["reduced_6"],
  ),
  (
    "a car lease with half its moms deductible: every rate, so no block on a rate misses it",
    [
      {"account_number": "5615", "debit_amount": 1125, "credit_amount": 0},
      {"account_number": "2640", "debit_amount": 125, "credit_amount": 0},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 1250},
    ],
    ["reduced_12", "reduced_6", "standard_25"],
  ),
  (
    "a refund of a 25 % purchase",
    [
      {"account_number": "1930", "debit_amount": 1250, "credit_amount": 0},
      {"account_number": "6540", "debit_amount": 0, "credit_amount": 1000},
      {"account_number": "2641", "debit_amount": 0, "credit_amount": 250},
    ],
    ["standard_25"],
  ),
  (
    "a reverse-charge purchase",
    [
      {"account_number": "6540", "debit_amount": 1000, "credit_amount": 0},
      {"account_number": "2645", "debit_amount": 250, "credit_amount": 0},
      {"account_number": "2614", "debit_amount": 0, "credit_amount": 250},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 1000},
    ],
    ["reverse_charge"],
  ),
  (
    "a 25 % sale",
    [
      {"account_number": "1930", "debit_amount": 1250, "credit_amount": 0},
      {"account_number": "3001", "debit_amount": 0, "credit_amount": 1000},
      {"account_number": "2611", "debit_amount": 0, "credit_amount": 250},
    ],
    ["standard_25"],
  ),
  (
    "a sale at 25 % and 12 %",
    [
      {"account_number": "1930", "debit_amount": 2370, "credit_amount": 0},
      {"account_number": "3001", "debit_amount": 0, "credit_amount": 1000},
      {"account_number": "2611", "debit_amount": 0, "credit_amount": 250},
      {"account_number": "3002", "debit_amount": 0, "credit_amount": 1000},
      {"account_number": "2621", "debit_amount": 0, "credit_amount": 120},
    ],
    ["reduced_12", "standard_25"],
  ),
  (
    "no VAT",
    [{"account_number": "6570", "debit_amount": 100, "credit_amount": 0}, {"account_number": "1930", "debit_amount": 0, "credit_amount": 100}],
    ["none"],
  ),
  ("no lines", [], ["none"]),
]

# The keys Accounted's SQL grant_counterparty_key answers for the TS's samples (which held TS and SQL to each other).
COUNTERPARTY_SAMPLES: list[tuple[str | None, str | None, str | None, str]] = [
  ("Spotify AB", None, "x", "spotify"),
  (None, None, "PAYPAL", ""),
  ("", "INTERNET BET 4", "x", ""),
  (None, None, "PAYPAL *SPOTIFY", "spotify"),
  ("Telia Sverige AB", None, None, "telia sverige"),
  (None, None, "SPOTIFY AB", "spotify"),
  (None, None, "", ""),
  (None, None, "A", ""),
]


class TestTheMatchingAgreesWithMatchTs:
  @pytest.mark.parametrize(("lines", "expected"), [pytest.param(lines, expected, id=case) for case, lines, expected in VAT_CASES])
  def test_booking_review_vat_classes(self, lines: list[Line], expected: list[str]) -> None:
    assert sorted(vat_classes_from_lines(lines)) == sorted(expected)

  def test_grant_counterparty_key_the_bank_row_identity(self) -> None:
    for merchant, original, description, key in COUNTERPARTY_SAMPLES:
      assert grant_counterparty_key(merchant, original, description) == key, (merchant, original, description)


# 3. commit_journal_entry: the last line


class TestCommitJournalEntryRefusesAMatchedDraftWithoutAPersonReviewedCommit:
  async def test_the_gate_with_a_rule_and_a_stamp_written_directly(self, session: AsyncSession, w: World) -> None:
    """No TS case: the gate itself, while save_booking_review_rule and commit_reviewed_journal_entry are stubs."""
    await insert_rule(session, w, ["6540"])
    entry_id = await bank_draft(session, w)

    async def refuses(actor_type: str | None, method: str) -> None:
      refused = await commit_as(session, w, entry_id, actor_type, method, w.owner_id)
      expect_refused(refused, "BOOKING_REVIEW_REQUIRED")
      assert getattr(refused.error, "hint", None) == "booking_review_required"
      assert (await entry_state(session, entry_id))["status"] == "draft"
      assert await sequences(session, w) == 0

    await refuses("user", "user_accept")
    await session.execute(
      text("INSERT INTO booking_review_stamps (journal_entry_id, company_id, reviewed_by, amount_sek, rules) VALUES (:e, :c, :u, 1250, '[]')"),
      {"e": entry_id, "c": w.company_id, "u": w.owner_id},
    )
    await refuses("api_key", "api_key")
    await refuses("user", "bulk_accept")
    assert posted_number(await commit_as(session, w, entry_id, "user", "user_accept", w.owner_id)) == 1

  async def test_a_draft_no_rule_matches_and_a_revoked_rule_are_not_gated(self, session: AsyncSession, w: World) -> None:
    await insert_rule(session, w, ["5010"])
    await insert_rule(session, w, ["6540"], revoked=True)
    assert posted_number(await commit_as(session, w, await bank_draft(session, w), "api_key", "api_key")) == 1

  @NEEDS_RULES
  async def test_refuses_an_api_key_a_bulk_accept_and_a_plain_commit_by_the_person_before_a_number_is_drawn(self, session: AsyncSession, w: World) -> None:
    await save_rule(session, w, counterparty="Spotify AB")
    entry_id = await bank_draft(session, w)
    before = await sequences(session, w)

    for actor, method, as_ in [
      ("api_key", "api_key", None),
      ("mcp_oauth", "api_key", None),
      ("user", "bulk_accept", None),
      ("user", "user_accept", None),
      (None, None, None),
      # The person's own session, committing without the review stamp.
      ("user", "user_accept", w.owner_id),
    ]:
      expect_refused(await commit_as(session, w, entry_id, actor, method, as_), "BOOKING_REVIEW_REQUIRED", "P0001")
      state = await entry_state(session, entry_id)
      assert state["status"] == "draft" and state["voucher_number"] == 0
    assert await sequences(session, w) == before
    assert await stamp(session, entry_id) is None

  @NEEDS_RULES
  async def test_posts_the_draft_from_a_person_review_as_that_person_with_a_stamp(self, session: AsyncSession, w: World) -> None:
    rule = await save_rule(session, w, counterparty="Spotify AB")
    entry_id = await bank_draft(session, w)

    assert posted_number(await step(session, w, w.member_id, reviewed(session, w, entry_id, None))) == 1
    assert await entry_state(session, entry_id) == {"status": "posted", "voucher_number": 1, "commit_method": "user_accept", "committed_actor_type": "user"}
    stamped = await stamp(session, entry_id)
    assert stamped is not None
    assert stamped["reviewed_by"] == w.member_id
    assert stamped["amount_sek"] == 1250
    assert stamped["limit_sek"] is None
    assert stamped["rules"] == [{"id": str(rule["id"]), "rule_id": str(rule["rule_id"]), "version": 1}]

  @NEEDS_RULES
  async def test_lets_the_service_role_commit_on_behalf_of_the_reviewer_it_names_never_a_viewer_or_nobody(self, session: AsyncSession, w: World) -> None:
    await save_rule(session, w, accounts=["6540"])
    entry_id = await bank_draft(session, w)
    expect_refused(await step(session, w, SERVICE, reviewed(session, w, entry_id, None)), "BOOKING_REVIEW_REVIEWER_DENIED", "42501")
    expect_refused(await step(session, w, SERVICE, reviewed(session, w, entry_id, w.viewer_id)), "BOOKING_REVIEW_REVIEWER_DENIED", "42501")
    assert posted_number(await step(session, w, SERVICE, reviewed(session, w, entry_id, w.admin_id))) == 1
    stamped = await stamp(session, entry_id)
    assert stamped is not None and stamped["reviewed_by"] == w.admin_id

  @NEEDS_RULES
  async def test_refuses_a_session_that_names_someone_else_and_a_viewer_session(self, session: AsyncSession, w: World) -> None:
    await save_rule(session, w, accounts=["6540"])
    entry_id = await bank_draft(session, w)
    expect_refused(await step(session, w, w.owner_id, reviewed(session, w, entry_id, w.member_id)), "BOOKING_REVIEW_REVIEWER_DENIED", "42501")
    expect_refused(await step(session, w, w.viewer_id, reviewed(session, w, entry_id, None)), "BOOKING_REVIEW_REVIEWER_DENIED", "42501")
    state = await entry_state(session, entry_id)
    assert state["status"] == "draft" and state["voucher_number"] == 0

  @NEEDS_RULES
  async def test_does_not_count_a_stamp_from_an_earlier_transaction(self, session: AsyncSession, w: World) -> None:
    rule = await save_rule(session, w, accounts=["6540"])
    entry_id = await bank_draft(session, w)
    await session.execute(
      text("""
        INSERT INTO booking_review_stamps (journal_entry_id, company_id, reviewed_by, reviewed_at, amount_sek, rules)
        VALUES (:e, :c, :u, now() - interval '1 minute', 1250, CAST(:rules AS jsonb))
      """),
      {"e": entry_id, "c": w.company_id, "u": w.owner_id, "rules": json.dumps([{"id": str(rule["id"]), "rule_id": str(rule["rule_id"]), "version": 1}])},
    )
    expect_refused(await commit_as(session, w, entry_id, "user", "user_accept", w.owner_id), "BOOKING_REVIEW_REQUIRED", "P0001")

  @NEEDS_RULES
  async def test_commits_a_draft_no_rule_matches_as_before_from_any_door_without_a_stamp(self, session: AsyncSession, w: World) -> None:
    await save_rule(session, w, counterparty="Telia Sverige AB")
    entry_id = await bank_draft(session, w)
    assert posted_number(await commit_as(session, w, entry_id, "api_key", "api_key")) == 1

    # The reviewed door on a draft no rule matches: posted, nothing stamped.
    second = await bank_draft(session, w)
    assert (await step(session, w, w.owner_id, reviewed(session, w, second, None))).error is None
    assert await stamp(session, second) is None

  async def test_commits_as_before_for_a_company_without_rules(self, session: AsyncSession, w: World) -> None:
    entry_id = await bank_draft(session, w)
    assert posted_number(await commit_as(session, w, entry_id, "api_key", "api_key")) == 1

  @NEEDS_RULES
  @pytest.mark.parametrize(
    ("args", "matched"),
    [
      pytest.param({"counterparty": "Spotify AB"}, True, id="the counterparty of the bank row"),
      pytest.param({"counterparty": "Telia Sverige AB"}, False, id="another counterparty"),
      pytest.param({"amount_from": 1250}, True, id="an amount the bank row reaches"),
      pytest.param({"amount_from": 2000}, False, id="an amount above the bank row"),
      pytest.param({"counterparty": "Spotify AB", "amount_from": 2000}, False, id="the counterparty from an amount the row does not reach"),
      pytest.param({"accounts": ["6540"]}, True, id="an account a line touches"),
      pytest.param({"accounts": ["1930"]}, True, id="the bank account"),
      pytest.param({"accounts": ["5410", "6250"]}, False, id="an account no line touches"),
      pytest.param({"vat": "standard_25"}, True, id="the VAT the lines carry"),
      pytest.param({"vat": "reduced_12"}, False, id="another rate"),
      pytest.param({"vat": "reverse_charge"}, False, id="reverse charge on a domestic purchase"),
      pytest.param({"vat": "none"}, False, id="no VAT on a purchase with VAT"),
      pytest.param({"accounts": ["6540"], "vat": "standard_25"}, True, id="account and VAT together"),
      pytest.param({"accounts": ["6540"], "vat": "reduced_6"}, False, id="account matching, VAT not"),
    ],
  )
  async def test_a_rule_on(self, session: AsyncSession, w: World, args: dict[str, Any], matched: bool) -> None:
    await save_rule(session, w, **args)
    entry_id = await bank_draft(session, w)
    result = await commit_as(session, w, entry_id, "api_key", "api_key")
    if matched:
      expect_refused(result, "BOOKING_REVIEW_REQUIRED", "P0001")
    else:
      assert posted_number(result) == 1

  @NEEDS_RULES
  async def test_matches_a_manual_samlingsverifikat_that_books_the_bank_row(self, session: AsyncSession, w: World) -> None:
    await save_rule(session, w, counterparty="Spotify AB")
    entry_id = await bank_draft(session, w, source_type="manual")
    expect_refused(await commit_as(session, w, entry_id, "user", "bulk_accept"), "BOOKING_REVIEW_REQUIRED", "P0001")

  @NEEDS_RULES
  async def test_leaves_an_archived_rule_out(self, session: AsyncSession, w: World) -> None:
    rule = await save_rule(session, w, counterparty="Spotify AB")
    assert (await step(session, w, w.owner_id, archive(session, w, rule["rule_id"]))).error is None
    entry_id = await bank_draft(session, w)
    assert (await commit_as(session, w, entry_id, "api_key", "api_key")).error is None


# 4. Exempt


class TestStornoAndImportsAreNeverMatched:
  @NEEDS_RULES
  @pytest.mark.parametrize("source_type", ["storno", "import"])
  async def test_commits_a_draft_with_the_same_lines_and_bank_row_from_an_api_key(self, session: AsyncSession, w: World, source_type: str) -> None:
    await save_rule(session, w, counterparty="Spotify AB", accounts=["6540"], vat="standard_25")
    entry_id = await bank_draft(session, w, source_type=source_type)
    assert posted_number(await commit_as(session, w, entry_id, "api_key", "api_key")) == 1
    assert await stamp(session, entry_id) is None


# 5. The booking_review attest limit


async def limit(session: AsyncSession, w: World, user_id: UUID, max_amount: int | None, scope: str = "booking_review") -> None:
  await session.execute(
    text("INSERT INTO company_attest_limits (company_id, user_id, scope, max_amount_sek, updated_by) VALUES (:c, :u, :s, :m, :by)"),
    {"c": w.company_id, "u": user_id, "s": scope, "m": max_amount, "by": w.owner_id},
  )


@NEEDS_RULES
class TestACoveringBookingReviewLimitWhenTheCompanyHasSetAny:
  async def test_refuses_a_reviewer_without_a_booking_review_limit_once_the_company_has_set_one(self, session: AsyncSession, w: World) -> None:
    await save_rule(session, w, counterparty="Spotify AB")
    await limit(session, w, w.admin_id, 50000)
    entry_id = await bank_draft(session, w)
    expect_refused(await step(session, w, w.owner_id, reviewed(session, w, entry_id, None)), "BOOKING_REVIEW_LIMIT", "42501")
    state = await entry_state(session, entry_id)
    assert state["status"] == "draft" and state["voucher_number"] == 0
    assert await stamp(session, entry_id) is None

  async def test_refuses_a_limit_below_the_bank_amount(self, session: AsyncSession, w: World) -> None:
    await save_rule(session, w, counterparty="Spotify AB")
    await limit(session, w, w.owner_id, 1000)
    entry_id = await bank_draft(session, w)
    expect_refused(await step(session, w, w.owner_id, reviewed(session, w, entry_id, None)), "BOOKING_REVIEW_LIMIT", "42501")

  @pytest.mark.parametrize(
    "max_amount",
    [pytest.param(2000, id="a covering limit"), pytest.param(1250, id="a limit equal to the amount"), pytest.param(None, id="no limit (NULL)")],
  )
  async def test_posts_and_records_it_on_the_stamp(self, session: AsyncSession, w: World, max_amount: int | None) -> None:
    await save_rule(session, w, counterparty="Spotify AB")
    await limit(session, w, w.owner_id, max_amount)
    entry_id = await bank_draft(session, w)
    assert posted_number(await step(session, w, w.owner_id, reviewed(session, w, entry_id, None))) == 1
    stamped = await stamp(session, entry_id)
    assert stamped is not None
    assert (stamped["reviewed_by"], stamped["amount_sek"], stamped["limit_sek"]) == (w.owner_id, 1250, max_amount)

  async def test_applies_no_limit_when_the_company_has_set_none_for_booking_review(self, session: AsyncSession, w: World) -> None:
    # supplier_invoice limits do not count.
    await save_rule(session, w, counterparty="Spotify AB")
    await limit(session, w, w.owner_id, 100, "supplier_invoice")
    entry_id = await bank_draft(session, w)
    assert (await step(session, w, w.owner_id, reviewed(session, w, entry_id, None))).error is None
    stamped = await stamp(session, entry_id)
    assert stamped is not None and (stamped["reviewed_by"], stamped["limit_sek"]) == (w.owner_id, None)
