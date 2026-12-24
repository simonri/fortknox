"""Port of tests/pg/archive-cash-account.pg.test.ts (10): archive_cash_account (20261027051317, PH 222), the
python_service port api.cash_accounts.manage.archive_cash_account_rpc. A bank account that removal must keep (booked,
ignored, match history, in use, ledger history) is turned off instead, with every row kept. Refused with a reason for a
connected or primary account, an invoice payee, one that can simply be removed, and one already off.

Caller roles as in test_pg_remove_cash_account. "anon cannot execute it" has no counterpart: there is no anonymous
database caller (PLAN 4.1 step 4, DECISIONS banking.tests.01); a context without any user is refused instead. Plus the
outcome archive_cash_account answers its doors, and src/lib/cash-accounts/__tests__/archive-codes.test.ts (2).
"""

import re
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.cash_accounts.manage import (
  BANK_ADMIN_MESSAGE,
  CASH_ACCOUNT_ARCHIVE_CODES,
  CASH_ACCOUNT_REMOVAL_CODES,
  CashAccountOperationContext,
  archive_cash_account,
  archive_cash_account_rpc,
)
from api.common.structured_errors import has_error_entry
from api.tests.banking.pg_world import as_service, as_user, refusal, rows, scalar, subset
from api.tests.banking.test_pg_remove_cash_account import World as RemoveWorld
from api.tests.fixtures.pg import insert_company_member, insert_user, seed_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

REPO = Path(__file__).resolve().parents[6]


class World(RemoveWorld):
  async def archive(self, cash_account_id: str, *, dry_run: bool = False) -> dict[str, Any]:
    return await archive_cash_account_rpc(self.session, self.owner.company_id, cash_account_id, None, dry_run)

  async def snapshot(self) -> dict[str, Any]:
    return await scalar(
      self.session,
      """SELECT jsonb_build_object(
           'cash', (SELECT coalesce(jsonb_object_agg(c.id, c.enabled), '{}') FROM cash_accounts c WHERE c.company_id = :c),
           'transactions', (SELECT coalesce(jsonb_agg(jsonb_build_object('id', t.id, 'cash', t.cash_account_id, 'je', t.journal_entry_id) ORDER BY t.id), '[]')
                              FROM transactions t WHERE t.company_id = :c),
           'audit', (SELECT count(*) FROM audit_log a WHERE a.company_id = :c AND a.table_name = 'cash_accounts'))""",
      c=self.owner.company_id,
    )

  async def expect_not_archived(self, cash_account_id: str, reason: str) -> None:
    await as_user(self.session, self.owner.user_id)
    before = await self.snapshot()
    dry = await self.archive(cash_account_id, dry_run=True)
    real = await self.archive(cash_account_id)
    assert subset(dry, {"ok": False, "reason": reason})
    assert real == dry
    await as_service(self.session)
    assert await self.snapshot() == before

  async def expect_archived(self, cash_account_id: str, kept_because: str, open_transactions: int) -> None:
    await as_service(self.session)
    before = (await self.snapshot())["transactions"]
    await as_user(self.session, self.owner.user_id)
    dry = await self.archive(cash_account_id, dry_run=True)
    assert subset(dry, {"ok": True, "dry_run": True, "kept_because": kept_because, "open_transactions": open_transactions})
    real = await self.archive(cash_account_id)
    assert subset(real, {"ok": True, "dry_run": False, "cash_account_id": cash_account_id, "kept_because": kept_because})
    await as_service(self.session)
    after = await self.snapshot()
    # Every row stays, untouched; only the account is turned off.
    assert after["transactions"] == before
    assert after["cash"][cash_account_id] is False
    audit = await rows(
      self.session,
      """SELECT actor_id, new_state FROM audit_log
          WHERE company_id = :c AND table_name = 'cash_accounts' AND record_id = :id AND jsonb_exists(new_state, 'archived')""",
      c=self.owner.company_id,
      id=cash_account_id,
    )
    assert len(audit) == 1
    assert str(audit[0]["actor_id"]) == str(self.owner.user_id)
    assert subset(audit[0]["new_state"], {"archived": True, "kept_because": kept_because, "open_transactions": open_transactions})

  def ctx(self) -> CashAccountOperationContext:
    return CashAccountOperationContext(session=self.session, company_id=self.owner.company_id, user_id=self.owner.user_id, log=structlog.get_logger("test"))


@pytest_asyncio.fixture
async def w(session: AsyncSession) -> World:
  return World(session, await seed_company(session))


class TestArchiveCashAccountWhatIsArchivedRowsKept:
  async def test_ledger_history_a_mistaken_account_on_a_ledger_with_the_company_own_history(self, w: World) -> None:
    await w.cash_account("1931", is_primary=True, iban=None, source="manual")
    wrong = await w.cash_account("1930")
    await w.posted_entry([("1930", 500, 0), ("2081", 0, 500)])
    await w.transaction(wrong)
    await w.transaction(wrong, amount=250)
    await w.expect_archived(wrong, "ledger_history", 2)

  async def test_booked_a_row_booked_by_mistake_keeps_its_verifikat_and_its_row(self, w: World) -> None:
    await w.cash_account("1930", is_primary=True, iban=None, source="manual")
    wrong = await w.cash_account("1931")
    entry_id = await w.posted_entry([("6991", 100, 0), ("1931", 0, 100)])
    await w.transaction(wrong)
    await w.transaction(wrong, journal_entry_id=entry_id)
    await w.expect_archived(wrong, "booked", 1)
    assert await scalar(w.session, "SELECT status FROM journal_entries WHERE id = :id", id=entry_id) == "posted"

  async def test_ignored_and_match_history_keep_their_rows_too(self, w: World) -> None:
    await w.cash_account("1930", is_primary=True, iban=None, source="manual")
    ignored = await w.cash_account("1931")
    await w.transaction(ignored, is_ignored=True)
    await w.expect_archived(ignored, "ignored", 0)

    matched = await w.cash_account("1932")
    row = await w.transaction(matched)
    await w.sql(
      "INSERT INTO payment_match_log(user_id, company_id, transaction_id, action) VALUES (:u, :c, :t, 'auto_suggested')",
      u=w.owner.user_id,
      c=w.owner.company_id,
      t=row,
    )
    await w.expect_archived(matched, "match_history", 1)


class TestArchiveCashAccountRefusalsChangeNothing:
  async def test_the_primary_is_refused_make_another_account_primary_first(self, w: World) -> None:
    primary = await w.cash_account("1930", is_primary=True)
    await w.posted_entry([("1930", 500, 0), ("2081", 0, 500)])
    await w.transaction(primary)
    await w.expect_not_archived(primary, "primary")

  async def test_an_active_bank_connection_is_refused(self, w: World) -> None:
    connection_id = str(uuid4())
    await w.sql(
      "INSERT INTO bank_connections(id, company_id, user_id, status, session_id) VALUES (:id, :c, :u, 'active', :s)",
      id=connection_id,
      c=w.owner.company_id,
      u=w.owner.user_id,
      s=str(uuid4()),
    )
    wrong = await w.cash_account("1931", bank_connection_id=connection_id, external_uid="uid-1")
    await w.transaction(wrong, is_ignored=True)
    await w.expect_not_archived(wrong, "bank_connected")

  async def test_an_invoice_payee_is_refused(self, w: World) -> None:
    payee = await w.cash_account("1931", invoice_payee=True, bankgiro="5050-1055")
    await w.transaction(payee, is_ignored=True)
    await w.expect_not_archived(payee, "invoice_payee")

  async def test_an_account_removal_can_take_is_refused_as_removable(self, w: World) -> None:
    clean = await w.cash_account("1931")
    await w.transaction(clean)
    await w.expect_not_archived(clean, "removable")

  async def test_an_account_already_off_is_refused(self, w: World) -> None:
    off = await w.cash_account("1931", enabled=False)
    await w.transaction(off, is_ignored=True)
    await w.expect_not_archived(off, "already_archived")

  @pytest.mark.parametrize("role", ["member", "viewer", None], ids=["member", "viewer", "no user"])
  async def test_is_refused(self, w: World, role: str | None) -> None:
    wrong = await w.cash_account("1931")
    await w.transaction(wrong, is_ignored=True)
    if role is not None:
      user_id: UUID = await insert_user(w.session)
      await insert_company_member(w.session, w.owner.company_id, user_id, role)
      await as_user(w.session, user_id)
    else:
      await as_service(w.session)
    for dry_run in (True, False):
      assert (await refusal(w.session, w.archive(wrong, dry_run=dry_run))).code == "42501"


class TestArchiveOutcome:
  async def test_answers_the_preview_then_the_archived_account(self, w: World) -> None:
    wrong = await w.cash_account("1931")
    await w.transaction(wrong, is_ignored=True)
    await as_user(w.session, w.owner.user_id)
    archived = {"cash_account_id": wrong, "ledger_account": "1931", "kept_because": "ignored", "open_transactions": 0}
    preview = await archive_cash_account(w.ctx(), wrong, dry_run=True)
    assert (preview.ok, preview.dry_run, preview.preview) == (True, True, archived)
    done = await archive_cash_account(w.ctx(), wrong)
    assert (done.ok, bool(done.dry_run), done.data) == (True, False, archived)

  async def test_names_each_refusal_in_its_own_code(self, w: World) -> None:
    clean = await w.cash_account("1931")
    await as_user(w.session, w.owner.user_id)
    refused = await archive_cash_account(w.ctx(), clean)
    assert (refused.ok, refused.code) == (False, "CASH_ACCOUNT_ARCHIVE_REMOVABLE")
    assert refused.details == {"cash_account_id": clean, "reason": "removable"}
    assert (await archive_cash_account(w.ctx(), str(uuid4()))).code == "CASH_ACCOUNT_NOT_FOUND"
    assert (await archive_cash_account(w.ctx(), "not-a-uuid")).code == "CASH_ACCOUNT_NOT_FOUND"

  async def test_forbids_a_member(self, w: World) -> None:
    wrong = await w.cash_account("1931")
    await w.sql("UPDATE company_members SET role = 'member' WHERE company_id = :c AND user_id = :u", c=w.owner.company_id, u=w.owner.user_id)
    await as_user(w.session, w.owner.user_id)
    refused = await archive_cash_account(w.ctx(), wrong)
    assert (refused.ok, refused.code, refused.message_sv) == (False, "FORBIDDEN", BANK_ADMIN_MESSAGE)

  async def test_the_dialog_offers_archiving_for_the_removal_refusals_where_the_rows_must_stay(self) -> None:
    source = (REPO / "apps/web/src/lib/cash-accounts/archive-codes.ts").read_text()
    offered = re.findall(r'"(CASH_ACCOUNT_\w+)"', source)
    assert sorted(offered) == sorted(CASH_ACCOUNT_REMOVAL_CODES[r] for r in ("booked", "ignored", "match_history", "in_use", "ledger_history"))
    assert CASH_ACCOUNT_REMOVAL_CODES["primary"] not in offered
    assert CASH_ACCOUNT_REMOVAL_CODES["bank_connected"] not in offered

  async def test_every_archive_refusal_maps_to_a_registered_error(self) -> None:
    for code in CASH_ACCOUNT_ARCHIVE_CODES.values():
      assert has_error_entry(code), code
