"""Port of tests/pg/journal-entry-verified-principal.pg.test.ts (20261016110000_journal_entry_verified_principal,
20261016110100_verified_actor_disagreements, 20261016130100_verified_actor_disagreements_key_actor).

Every commit records, beside the actor the application asserts (committed_actor_type / committed_actor_label), the
principal the database itself observed: committed_auth_role and committed_auth_uid. Record-only: the stamp never refuses
and never fails a commit. verified_actor_disagreements() lists the commits the planned refusal rules would have stopped.

What differs from Accounted (DECISIONS 2026-12-02): the application connects with one login role, so
committed_auth_role is that role for every caller, never Supabase's authenticated or service_role; the signed-in user is
app.user_id, not auth.uid().
- The claims without a usable subject come down to one: an app.user_id set to ''.
- verified_actor_disagreements is a kept SQL function whose rules read the role 'authenticated', so its cases commit
  through the real RPC a draft that already carries Accounted's observation, with the stamp trigger off (`commit_as`),
  as the TS forged its row without a uid.
- One transaction gives every commit the same committed_at, so the function's rows come in entry id order.

Dropped: "is for operators only" (EXECUTE grants of the Data API roles, which do not exist here, PLAN 4.1 step 4).
"""

from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import journal_rpc
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.journal_rpc import RpcError
from api.tests.banking.pg_world import rows
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  commit_checks,
  insert_balanced_lines,
  insert_company_member,
  insert_draft_journal_entry,
  insert_lines,
  insert_user,
  refused,
  scalar,
  seed_company,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# A role every Postgres has and a superuser may take, for "the role the statement ran as".
ANOTHER_ROLE = "pg_monitor"


async def stamp(session: AsyncSession, entry_id: UUID) -> dict[str, Any]:
  [row] = await rows(
    session,
    """
    SELECT status, voucher_number, commit_method, committed_actor_type, committed_actor_label, committed_by,
           committed_auth_role, committed_auth_uid
      FROM journal_entries WHERE id = :id
    """,
    id=entry_id,
  )
  return row


async def login_role(session: AsyncSession) -> str:
  role: str = await scalar(session, "SELECT session_user::text")
  return role


async def prepared_draft(session: AsyncSession, s: Seeded) -> UUID:
  entry_id = await insert_draft_journal_entry(session, s)
  await insert_balanced_lines(session, entry_id, 1250)
  return entry_id


async def commit(session: AsyncSession, s: Seeded, entry_id: UUID, method: str | None = None, actor: CommitActor | None = None) -> int:
  """commit_journal_entry with the asserted actor, by whoever the session's context says is signed in."""

  async def call() -> dict[str, int]:
    return await journal_rpc.commit_journal_entry(session, s.company_id, entry_id, method)

  number = (await (run_with_actor(actor, call) if actor is not None else call()))["voucher_number"]
  await commit_checks(session)
  return number


async def stamp_trigger(session: AsyncSession, action: str) -> None:
  # ALTER TABLE refuses a table with pending trigger events: the deferred balance check runs first.
  await commit_checks(session)
  await session.execute(text(f"ALTER TABLE journal_entries {action} TRIGGER stamp_journal_entry_verified_principal"))


async def commit_as(session: AsyncSession, s: Seeded, entry_id: UUID, role: str, uid: UUID | None, actor: CommitActor) -> None:
  """The commit as Accounted's database would have observed it: `role` and `uid` are its two stamp columns."""
  await stamp_trigger(session, "DISABLE")
  await session.execute(
    text("UPDATE journal_entries SET committed_auth_role = :role, committed_auth_uid = :uid WHERE id = :id"), {"role": role, "uid": uid, "id": entry_id}
  )
  await commit(session, s, entry_id, "user_accept", actor)
  await stamp_trigger(session, "ENABLE")


@dataclass(frozen=True, slots=True)
class Callers:
  session: AsyncSession
  s: Seeded

  async def signed_in(self, user_id: UUID, entry_id: UUID, actor_type: str, label: str | None = None) -> None:
    await commit_as(self.session, self.s, entry_id, "authenticated", user_id, CommitActor(actor_type, label))

  async def service_role(self, entry_id: UUID, actor_type: str, label: str | None = None) -> None:
    await commit_as(self.session, self.s, entry_id, "service_role", None, CommitActor(actor_type, label))


async def disagreements(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  return await rows(
    session,
    """
    SELECT journal_entry_id, asserted_actor_type, asserted_actor_label, asserted_user_id, verified_role, verified_uid, reason
      FROM public.verified_actor_disagreements(:c)
    """,
    c=company_id,
  )


def in_order(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return sorted(found, key=lambda r: (r["journal_entry_id"], r["reason"]))


async def add_colleague(session: AsyncSession, s: Seeded) -> UUID:
  colleague = await insert_user(session)
  await insert_company_member(session, s.company_id, colleague, "member")
  return colleague


UNSTAMPED_DRAFT = {"status": "draft", "voucher_number": 0, "committed_auth_role": None, "committed_auth_uid": None}


class TestCommitJournalEntryStampsTheVerifiedPrincipalBesideTheAssertedActor:
  async def test_a_signed_in_user_the_login_role_and_the_uid_of_the_session(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await prepared_draft(session, s)
    async with as_user(session, s.user_id, s.company_id):
      assert await commit(session, s, entry_id, "user_accept", CommitActor("user", "anna@example.test")) == 1
    assert await stamp(session, entry_id) == {
      "status": "posted",
      "voucher_number": 1,
      "commit_method": "user_accept",
      "committed_actor_type": "user",
      "committed_actor_label": "anna@example.test",
      "committed_by": s.user_id,
      "committed_auth_role": await login_role(session),
      "committed_auth_uid": s.user_id,
    }

  async def test_the_server_path_api_key_mcp_cron_has_no_uid(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await prepared_draft(session, s)
    await commit(session, s, entry_id, None, CommitActor("cron", "bank-sync"))
    assert await stamp(session, entry_id) == {
      "status": "posted",
      "voucher_number": 1,
      "commit_method": None,
      "committed_actor_type": "cron",
      "committed_actor_label": "bank-sync",
      "committed_by": s.user_id,
      "committed_auth_role": await login_role(session),
      "committed_auth_uid": None,
    }

  async def test_a_connection_with_no_context_at_all_still_commits_stamped_with_its_login_role(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await prepared_draft(session, s)
    assert await scalar(session, "SELECT nullif(current_setting('app.user_id', true), '')") is None
    await commit(session, s, entry_id, None, CommitActor("system", "operator script"))
    after = await stamp(session, entry_id)
    assert (after["status"], after["voucher_number"]) == ("posted", 1)
    assert (after["committed_actor_type"], after["committed_actor_label"]) == ("system", "operator script")
    assert (after["committed_auth_role"], after["committed_auth_uid"]) == (await login_role(session), None)

  async def test_a_context_without_a_usable_subject_still_commits(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await prepared_draft(session, s)
    await session.execute(text("SELECT set_config('app.user_id', '', true)"))
    await commit(session, s, entry_id)
    after = await stamp(session, entry_id)
    assert (after["status"], after["voucher_number"]) == ("posted", 1)
    assert (after["committed_auth_role"], after["committed_auth_uid"]) == (await login_role(session), None)

  async def test_never_raises_on_a_user_id_that_is_not_a_uuid_and_keeps_the_role_it_read(self, session: AsyncSession) -> None:
    """The stamp alone, on a scratch table carrying the columns it reads: the posting path refuses such a context
    before the stamp runs, so this pins that the stamp would never be the reason."""
    for sql in (
      """CREATE TEMP TABLE verified_principal_probe (
           id integer PRIMARY KEY, status text NOT NULL DEFAULT 'draft', committed_auth_role text, committed_auth_uid uuid
         ) ON COMMIT DROP""",
      """CREATE TRIGGER stamp_probe BEFORE INSERT OR UPDATE ON verified_principal_probe
           FOR EACH ROW EXECUTE FUNCTION public.stamp_journal_entry_verified_principal()""",
      f"GRANT SELECT, INSERT, UPDATE ON verified_principal_probe TO {ANOTHER_ROLE}",
      "SELECT set_config('app.user_id', 'not-a-uuid', true)",
    ):
      await session.execute(text(sql))

    # The probe really exercises the failure: the user lookup raises here.
    async with refused(session) as refusal:
      await session.execute(text("SELECT app.current_user_id()"))
    assert refusal.sqlstate == "22P02"

    await session.execute(text("INSERT INTO verified_principal_probe (id) VALUES (1), (2)"))
    await session.execute(text("UPDATE verified_principal_probe SET status = 'posted' WHERE id = 1"))
    await session.execute(text(f"SET LOCAL ROLE {ANOTHER_ROLE}"))
    await session.execute(text("UPDATE verified_principal_probe SET status = 'posted' WHERE id = 2"))
    await session.execute(text("RESET ROLE"))

    assert await rows(session, "SELECT * FROM verified_principal_probe ORDER BY id") == [
      {"id": 1, "status": "posted", "committed_auth_role": await login_role(session), "committed_auth_uid": None},
      {"id": 2, "status": "posted", "committed_auth_role": ANOTHER_ROLE, "committed_auth_uid": None},
    ]


class TestTheStampIsTheDatabaseObservationNeverTheCallerValue:
  async def test_a_draft_carries_no_stamp_whatever_its_insert_or_update_says(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await insert_draft_journal_entry(session, s)
    await session.execute(
      text("UPDATE journal_entries SET committed_auth_role = 'service_role', committed_auth_uid = :u WHERE id = :id"), {"u": s.user_id, "id": entry_id}
    )
    assert UNSTAMPED_DRAFT.items() <= (await stamp(session, entry_id)).items()

  async def test_the_commit_overwrites_a_value_the_posting_statement_sets_itself(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await prepared_draft(session, s)
    await session.execute(
      text("UPDATE journal_entries SET status = 'posted', committed_auth_role = 'authenticated', committed_auth_uid = :u WHERE id = :id"),
      {"u": s.user_id, "id": entry_id},
    )
    after = await stamp(session, entry_id)
    assert (after["status"], after["committed_auth_role"], after["committed_auth_uid"]) == ("posted", await login_role(session), None)

  async def test_is_frozen_once_posted_a_direct_edit_is_refused_and_a_reversal_keeps_the_stamp(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await prepared_draft(session, s)
    async with as_user(session, s.user_id, s.company_id):
      await commit(session, s, entry_id, "user_accept", CommitActor("user"))

    async with refused(session, "(?i)Cannot modify a posted journal entry"):
      await session.execute(text("UPDATE journal_entries SET committed_auth_role = 'service_role' WHERE id = :id"), {"id": entry_id})

    storno_id = await scalar(
      session,
      """
      INSERT INTO journal_entries
        (user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status, reverses_id)
      VALUES (:u, :c, :fp, 0, 'A', :d, 'storno', 'storno', 'draft', :original) RETURNING id
      """,
      u=s.user_id,
      c=s.company_id,
      fp=s.fiscal_period_id,
      d=date(2026, 6, 15),
      original=entry_id,
    )
    await insert_lines(session, storno_id, (Line("1930", credit_amount=1250), Line("3001", debit_amount=1250)))
    await commit(session, s, storno_id, None, CommitActor("api_key", "Key"))
    # The reversed branch of the immutability trigger lists the fields it locks; the stamp is held by its own trigger,
    # so a statement that tries to rewrite it during the reversal leaves it as it was.
    await session.execute(
      text("""
        UPDATE journal_entries SET status = 'reversed', reversed_by_id = :storno, committed_auth_role = 'service_role', committed_auth_uid = NULL
         WHERE id = :id AND status = 'posted'
      """),
      {"storno": storno_id, "id": entry_id},
    )

    role = await login_role(session)
    original = await stamp(session, entry_id)
    assert (original["status"], original["committed_auth_role"], original["committed_auth_uid"]) == ("reversed", role, s.user_id)
    storno = await stamp(session, storno_id)
    assert (storno["status"], storno["committed_actor_type"]) == ("posted", "api_key")
    assert (storno["committed_auth_role"], storno["committed_auth_uid"]) == (role, None)


class TestEverythingElseAboutACommitIsUnchanged:
  async def test_numbers_stay_sequential_across_principals_and_the_audit_row_and_event_name_the_asserted_actor(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    first, second, third = [await prepared_draft(session, s) for _ in range(3)]
    async with as_user(session, s.user_id, s.company_id):
      n1 = await commit(session, s, first, "user_accept", CommitActor("user"))
    n2 = await commit(session, s, second, "api_key", CommitActor("api_key", "Key A"))
    n3 = await commit(session, s, third)
    assert [n1, n2, n3] == [1, 2, 3]

    audit = await rows(session, "SELECT actor_type, actor_label FROM audit_log WHERE record_id = :id AND action = 'COMMIT'", id=second)
    assert audit == [{"actor_type": "api_key", "actor_label": "Key A"}]

    events = await rows(session, "SELECT data FROM event_log WHERE entity_id = :id AND event_type = 'journal_entry.committed'", id=first)
    assert len(events) == 1
    entry = events[0]["data"]["entry"]
    assert entry["committed_actor_type"] == "user"
    assert (entry["committed_auth_role"], entry["committed_auth_uid"]) == (await login_role(session), str(s.user_id))

  async def test_an_unbalanced_entry_is_still_refused_and_stays_an_unstamped_draft(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await insert_draft_journal_entry(session, s)
    await insert_lines(session, entry_id, (Line("1930", debit_amount=100), Line("3001", credit_amount=90)))
    async with as_user(session, s.user_id, s.company_id), refused(session, "(?i)balance"):
      await commit(session, s, entry_id, "user_accept", CommitActor("user"))
    assert UNSTAMPED_DRAFT.items() <= (await stamp(session, entry_id)).items()

  async def test_a_locked_period_is_still_refused_and_the_entry_stays_an_unstamped_draft(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await prepared_draft(session, s)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": s.fiscal_period_id})
    async with as_user(session, s.user_id, s.company_id):
      with pytest.raises(RpcError, match="locked/closed fiscal period"):
        await commit(session, s, entry_id, None, CommitActor("user"))
    assert UNSTAMPED_DRAFT.items() <= (await stamp(session, entry_id)).items()

  async def test_the_stamp_is_a_plain_trigger_not_security_definer_one_per_table_no_constraint_on_the_columns(self, session: AsyncSession) -> None:
    assert await rows(
      session,
      "SELECT prosecdef FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname = 'stamp_journal_entry_verified_principal'",
    ) == [{"prosecdef": False}]
    assert await rows(
      session,
      """
      SELECT tgname FROM pg_trigger
       WHERE tgrelid = 'public.journal_entries'::regclass AND NOT tgisinternal
         AND tgfoid = 'public.stamp_journal_entry_verified_principal()'::regprocedure
      """,
    ) == [{"tgname": "stamp_journal_entry_verified_principal"}]
    constraints = await rows(
      session,
      """
      SELECT conname FROM pg_constraint c JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
       WHERE c.conrelid = 'public.journal_entries'::regclass AND a.attname IN ('committed_auth_role', 'committed_auth_uid')
      """,
    )
    assert constraints == []


class TestVerifiedActorDisagreementsTheCommitsThePlannedRefusalRulesWouldStop:
  async def test_lists_an_end_user_asserting_a_machine_actor_and_a_uid_other_than_the_entry_user_and_nothing_else(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    colleague_id = await add_colleague(session, s)
    honest, machine, colleague, service_cron, direct = [await prepared_draft(session, s) for _ in range(5)]
    callers = Callers(session, s)

    await callers.signed_in(s.user_id, honest, "user")
    await callers.signed_in(s.user_id, machine, "cron", "nightly")
    # A colleague posts the owner's draft: legitimate today, and exactly the case the data has to size before the uid
    # rule may refuse anything.
    await callers.signed_in(colleague_id, colleague, "user")
    await callers.service_role(service_cron, "cron", "nightly")
    await commit(session, s, direct, None, CommitActor("system", "script"))

    assert await disagreements(session, s.company_id) == in_order(
      [
        {
          "journal_entry_id": machine,
          "asserted_actor_type": "cron",
          "asserted_actor_label": "nightly",
          "asserted_user_id": s.user_id,
          "verified_role": "authenticated",
          "verified_uid": s.user_id,
          "reason": "end_user_asserted_machine_actor",
        },
        {
          "journal_entry_id": colleague,
          "asserted_actor_type": "user",
          "asserted_actor_label": None,
          "asserted_user_id": s.user_id,
          "verified_role": "authenticated",
          "verified_uid": colleague_id,
          "reason": "verified_uid_differs_from_entry_user",
        },
      ]
    )
    later = "SELECT count(*) FROM public.verified_actor_disagreements(:c, now() + interval '1 day')"
    assert await scalar(session, later, c=s.company_id) == 0

  async def test_lists_a_signed_in_commit_asserting_a_key_actor_and_none_of_the_same_actors_on_the_service_role(self, session: AsyncSession) -> None:
    """20261016130100: a key actor is asserted only on the service-role doors (v1, MCP); a person's own session naming
    one is listed as its own reason."""
    s = await seed_company(session)
    callers = Callers(session, s)
    signed_in: dict[str, UUID] = {}
    for actor_type in ("service_account", "api_key", "mcp_oauth"):
      signed_in[actor_type] = await prepared_draft(session, s)
      await callers.signed_in(s.user_id, signed_in[actor_type], actor_type, f"{actor_type} label")
      await callers.service_role(await prepared_draft(session, s), actor_type, f"{actor_type} label")
    # The in-app assistant commits on the person's own session: not a key actor.
    await callers.signed_in(s.user_id, await prepared_draft(session, s), "agent_chat")

    assert await disagreements(session, s.company_id) == in_order(
      [
        {
          "journal_entry_id": entry_id,
          "asserted_actor_type": actor_type,
          "asserted_actor_label": f"{actor_type} label",
          "asserted_user_id": s.user_id,
          "verified_role": "authenticated",
          "verified_uid": s.user_id,
          "reason": "end_user_asserted_key_actor",
        }
        for actor_type, entry_id in signed_in.items()
      ]
    )

  async def test_keeps_the_machine_actor_rule_beside_the_key_actor_rule_one_row_per_commit_and_reason(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    colleague_id = await add_colleague(session, s)
    key_by_colleague, cron = [await prepared_draft(session, s) for _ in range(2)]
    callers = Callers(session, s)
    # A colleague's session on the owner's draft, asserting an API key: both the key rule and the uid rule apply.
    await callers.signed_in(colleague_id, key_by_colleague, "api_key", "Key")
    await callers.signed_in(s.user_id, cron, "cron", "nightly")

    found = [{k: r[k] for k in ("journal_entry_id", "reason")} for r in await disagreements(session, s.company_id)]
    assert found == in_order(
      [
        {"journal_entry_id": key_by_colleague, "reason": "end_user_asserted_key_actor"},
        {"journal_entry_id": key_by_colleague, "reason": "verified_uid_differs_from_entry_user"},
        {"journal_entry_id": cron, "reason": "end_user_asserted_machine_actor"},
      ]
    )

  async def test_flags_an_authenticated_commit_whose_uid_could_not_be_read(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await prepared_draft(session, s)
    await stamp_trigger(session, "DISABLE")
    await session.execute(
      text("UPDATE journal_entries SET status = 'posted', committed_auth_role = 'authenticated', committed_auth_uid = NULL WHERE id = :id"),
      {"id": entry_id},
    )
    found = [(r["journal_entry_id"], r["reason"]) for r in await disagreements(session, s.company_id)]
    assert found == [(entry_id, "end_user_without_uid")]

  async def test_stays_a_read_only_security_invoker_stable_function_after_20261016130100(self, session: AsyncSession) -> None:
    assert await rows(
      session,
      """
      SELECT p.prosecdef, p.provolatile::text AS provolatile, l.lanname::text AS lanname
        FROM pg_proc p JOIN pg_language l ON l.oid = p.prolang
       WHERE p.oid = 'public.verified_actor_disagreements(uuid, timestamptz)'::regprocedure
      """,
    ) == [{"prosecdef": False, "provolatile": "s", "lanname": "sql"}]
