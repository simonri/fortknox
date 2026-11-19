"""Port of tests/pg/remove-cash-account.pg.test.ts (16): remove_cash_account (20260927212000, #3130), the python_service
port api.cash_accounts.manage.remove_cash_account_rpc. A bank account that never became bookkeeping leaves together
with its transactions, in one transaction, or not at all, with the reason.

Caller roles become session contexts (pg_world): `asUser` is `as_user`, `asServiceRole` and `asSuperuser` are both
the context without a user (`as_service`), the trusted server path. The anon half of "a session caller cannot name
another actor, and anon cannot execute it" is not ported: there is no anonymous database caller (PLAN 4.1 step 4,
DECISIONS banking.tests.01); the forged-actor half runs as written.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.cash_accounts.manage import remove_cash_account_rpc
from api.tests.banking.pg_world import as_service, as_user, refusal, rows, scalar, subset
from api.tests.fixtures.pg import Line, Seeded, insert_company_member, insert_posted_journal_entry, insert_user, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class World:
  def __init__(self, session: AsyncSession, owner: Seeded) -> None:
    self.session = session
    self.owner = owner

  async def sql(self, statement: str, **params: Any) -> None:
    await self.session.execute(text(statement), params)

  async def cash_account(self, ledger: str, **overrides: Any) -> str:
    row: dict[str, Any] = {
      "id": str(uuid4()),
      "company_id": self.owner.company_id,
      "ledger_account": ledger,
      "currency": "SEK",
      "name": f"Konto {ledger}",
      "iban": f"SE00000000000000000{ledger}",
      "source": "enable_banking",
      "is_primary": False,
      "enabled": True,
      **overrides,
    }
    await self.sql(f"INSERT INTO cash_accounts({', '.join(row)}) VALUES ({', '.join(':' + k for k in row)})", **row)
    return row["id"]

  async def transaction(self, cash_account_id: str, **overrides: Any) -> str:
    row: dict[str, Any] = {
      "id": str(uuid4()),
      "company_id": self.owner.company_id,
      "user_id": self.owner.user_id,
      "cash_account_id": cash_account_id,
      "date": date(2026, 6, 1),
      "description": "Synced by mistake",
      "amount": -100,
      "currency": "SEK",
      "category": "uncategorized",
      "external_id": str(uuid4()),
      **overrides,
    }
    await self.sql(f"INSERT INTO transactions({', '.join(row)}) VALUES ({', '.join(':' + k for k in row)})", **row)
    return row["id"]

  async def posted_entry(self, lines: list[tuple[str, int, int]]) -> UUID:
    """A posted verifikat (voucher number 0, series A, as the TS's raw fixture)."""
    return await insert_posted_journal_entry(
      self.session, self.owner, voucher_number=0, description="PG remove fixture", lines=[Line(a, debit_amount=d, credit_amount=c) for a, d, c in lines]
    )

  async def document(self) -> str:
    document_id = str(uuid4())
    await self.sql(
      """INSERT INTO document_attachments(id, user_id, company_id, file_name, mime_type, file_size_bytes, storage_path, sha256_hash, upload_source)
         VALUES (:id, :u, :c, 'kvitto.pdf', 'application/pdf', 1024, :path, :hash, 'file_upload')""",
      id=document_id,
      u=self.owner.user_id,
      c=self.owner.company_id,
      path=f"documents/{self.owner.company_id}/{document_id}.pdf",
      hash=uuid4().hex.ljust(64, "0"),
    )
    return document_id

  async def remove(self, cash_account_id: str, *, dry_run: bool = False, company_id: UUID | None = None, user_id: UUID | None = None) -> dict[str, Any]:
    return await remove_cash_account_rpc(self.session, company_id or self.owner.company_id, cash_account_id, user_id, dry_run)

  async def snapshot(self) -> dict[str, Any]:
    return await scalar(
      self.session,
      """SELECT jsonb_build_object(
           'cash', (SELECT coalesce(jsonb_agg(c.id ORDER BY c.id), '[]') FROM cash_accounts c WHERE c.company_id = :c),
           'transactions', (SELECT coalesce(jsonb_agg(jsonb_build_object('id', t.id, 'cash', t.cash_account_id) ORDER BY t.id), '[]')
                              FROM transactions t WHERE t.company_id = :c),
           'audit', (SELECT count(*) FROM audit_log a WHERE a.company_id = :c AND a.table_name = 'cash_accounts' AND a.action = 'DELETE'))""",
      c=self.owner.company_id,
    )

  async def expect_refused(self, cash_account_id: str, reason: str) -> dict[str, Any]:
    """A refusal, and nothing moved, for a dry run and a real call alike."""
    await as_user(self.session, self.owner.user_id)
    before = await self.snapshot()
    dry = await self.remove(cash_account_id, dry_run=True)
    real = await self.remove(cash_account_id)
    assert subset(dry, {"ok": False, "reason": reason})
    assert real == dry
    await as_service(self.session)
    assert await self.snapshot() == before
    return real


@pytest_asyncio.fixture
async def w(session: AsyncSession) -> World:
  return World(session, await seed_company(session))


class TestRemoveCashAccountWhatGoes:
  async def test_removes_a_clean_account_with_its_unbooked_rows_leaves_the_rest_and_logs_who_which_and_how_many(self, w: World) -> None:
    primary = await w.cash_account("1930", is_primary=True, iban=None, source="manual")
    primary_row = await w.transaction(primary)
    wrong = await w.cash_account("1931")
    plain = await w.transaction(wrong)
    doc_id = await w.document()
    with_doc = await w.transaction(wrong, document_id=doc_id, amount=250)
    matched = await w.transaction(wrong)
    await w.sql(
      "INSERT INTO invoice_inbox_items(company_id, user_id, document_id, matched_transaction_id) VALUES (:c, :u, :d, :t)",
      c=w.owner.company_id,
      u=w.owner.user_id,
      d=doc_id,
      t=matched,
    )

    await as_user(w.session, w.owner.user_id)
    dry = await w.remove(wrong, dry_run=True)
    assert dry == {"ok": True, "dry_run": True, "cash_account_id": wrong, "ledger_account": "1931", "transactions": 3, "underlag": 2}
    await as_service(w.session)
    assert await scalar(w.session, "SELECT count(*)::int FROM transactions WHERE cash_account_id = :id", id=wrong) == 3

    await as_user(w.session, w.owner.user_id)
    assert await w.remove(wrong) == {
      "ok": True,
      "dry_run": False,
      "cash_account_id": wrong,
      "ledger_account": "1931",
      "deleted_transactions": 3,
      "released_underlag": 2,
      "released_obligations": 0,
    }
    await as_service(w.session)

    assert await rows(w.session, "SELECT id FROM cash_accounts WHERE id = :id", id=wrong) == []
    assert await rows(w.session, "SELECT id FROM transactions WHERE id = ANY(CAST(:ids AS uuid[]))", ids=[plain, with_doc, matched]) == []
    # The primary's own row is untouched and stays where it was.
    assert await rows(w.session, "SELECT cash_account_id::text FROM transactions WHERE id = :id", id=primary_row) == [{"cash_account_id": primary}]
    # The underlag is never deleted; only its pairing with the removed row goes.
    assert len(await rows(w.session, "SELECT id FROM document_attachments WHERE id = :id", id=doc_id)) == 1
    assert await rows(w.session, "SELECT matched_transaction_id FROM invoice_inbox_items WHERE document_id = :d", d=doc_id) == [
      {"matched_transaction_id": None}
    ]

    audit = await rows(
      w.session,
      """SELECT user_id, actor_id, action, table_name, record_id::text, old_state, new_state FROM audit_log
          WHERE company_id = :c AND table_name = 'cash_accounts' AND record_id = :id""",
      c=w.owner.company_id,
      id=wrong,
    )
    assert len(audit) == 1
    assert subset(
      audit[0],
      {
        "user_id": w.owner.user_id,
        "actor_id": w.owner.user_id,
        "action": "DELETE",
        "record_id": wrong,
        "old_state": {"id": wrong, "name": "Konto 1931", "ledger_account": "1931", "currency": "SEK"},
        "new_state": {"name": "Konto 1931", "ledger_account": "1931", "deleted_transactions": 3, "released_underlag": 2},
      },
    )
    # The wrong account is often a private one: its bank identity does not go into the immutable log.
    assert "iban" not in audit[0]["old_state"]
    assert "balance" not in audit[0]["old_state"]

  async def test_removes_an_account_that_holds_no_transactions_at_all(self, w: World) -> None:
    empty = await w.cash_account("1932")
    await as_user(w.session, w.owner.user_id)
    assert subset(await w.remove(empty), {"ok": True, "deleted_transactions": 0})

  async def test_puts_a_matched_agreement_obligation_back_to_expected_instead_of_failing_its_check(self, w: World) -> None:
    wrong = await w.cash_account("1931")
    row = await w.transaction(wrong)
    doc_id = await w.document()
    agreement_id = await scalar(
      w.session,
      """INSERT INTO agreements(company_id, kind, title, amount, period, starts_on, ends_on, source_document_id)
         VALUES (:c, 'rental', 'Hyresavtal', 100, 'monthly', '2026-01-01', '2028-12-31', :d) RETURNING id""",
      c=w.owner.company_id,
      d=doc_id,
    )
    obligation_id = await scalar(
      w.session,
      """INSERT INTO agreement_obligations(company_id, agreement_id, kind, due_on, amount, status, transaction_id, matched_basis, matched_at)
         VALUES (:c, :a, 'payment', '2026-06-01', 100, 'matched', :t, 'guessed', now()) RETURNING id""",
      c=w.owner.company_id,
      a=agreement_id,
      t=row,
    )

    await as_user(w.session, w.owner.user_id)
    assert subset(await w.remove(wrong), {"ok": True, "deleted_transactions": 1, "released_obligations": 1})
    await as_service(w.session)
    assert await rows(w.session, "SELECT status, transaction_id, matched_basis, matched_at FROM agreement_obligations WHERE id = :id", id=obligation_id) == [
      {"status": "expected", "transaction_id": None, "matched_basis": None, "matched_at": None}
    ]

  async def test_treats_a_row_whose_connection_is_already_revoked_as_free(self, w: World) -> None:
    connection_id = str(uuid4())
    await w.sql(
      "INSERT INTO bank_connections(id, company_id, user_id, status) VALUES (:id, :c, :u, 'revoked')", id=connection_id, c=w.owner.company_id, u=w.owner.user_id
    )
    wrong = await w.cash_account("1931", bank_connection_id=connection_id, external_uid="uid-1")
    await w.transaction(wrong)
    await as_user(w.session, w.owner.user_id)
    assert subset(await w.remove(wrong), {"ok": True, "deleted_transactions": 1})

  async def test_attributes_a_service_role_call_to_p_user_id(self, w: World) -> None:
    wrong = await w.cash_account("1931")
    await w.transaction(wrong)
    await as_service(w.session)
    assert subset(await w.remove(wrong, user_id=w.owner.user_id), {"ok": True, "deleted_transactions": 1})
    assert await rows(w.session, "SELECT user_id FROM audit_log WHERE record_id = :id AND table_name = 'cash_accounts'", id=wrong) == [
      {"user_id": w.owner.user_id}
    ]


class TestRemoveCashAccountWhatRefusesWithNothingRemoved:
  async def test_a_booked_row_blocks_journal_entry_id_on_the_row(self, w: World) -> None:
    wrong = await w.cash_account("1931")
    entry_id = await w.posted_entry([("6991", 100, 0), ("1931", 0, 100)])
    await w.transaction(wrong)
    await w.transaction(wrong, journal_entry_id=entry_id)
    # The ledger has history too; the more precise reason wins.
    assert await w.expect_refused(wrong, "booked") == {"ok": False, "reason": "booked", "transactions": 1}

  async def test_a_voucher_link_blocks(self, w: World) -> None:
    wrong = await w.cash_account("1931")
    entry_id = await w.posted_entry([("1930", 1000, 0), ("3001", 0, 1000)])
    row = await w.transaction(wrong)
    await w.sql(
      """INSERT INTO transaction_voucher_links(company_id, user_id, transaction_id, journal_entry_id, role, allocated_amount)
         VALUES (:c, :u, :t, :je, 'other', 100)""",
      c=w.owner.company_id,
      u=w.owner.user_id,
      t=row,
      je=entry_id,
    )
    await w.expect_refused(wrong, "booked")

  async def test_an_ignored_row_blocks(self, w: World) -> None:
    wrong = await w.cash_account("1931")
    await w.transaction(wrong)
    await w.transaction(wrong, is_ignored=True)
    assert await w.expect_refused(wrong, "ignored") == {"ok": False, "reason": "ignored", "transactions": 1}

  async def test_payment_match_history_blocks_the_log_is_append_only(self, w: World) -> None:
    wrong = await w.cash_account("1931")
    row = await w.transaction(wrong)
    await w.sql(
      "INSERT INTO payment_match_log(user_id, company_id, transaction_id, action) VALUES (:u, :c, :t, 'auto_suggested')",
      u=w.owner.user_id,
      c=w.owner.company_id,
      t=row,
    )
    await w.expect_refused(wrong, "match_history")

  async def test_an_active_bank_connection_blocks(self, w: World) -> None:
    connection_id = str(uuid4())
    await w.sql(
      "INSERT INTO bank_connections(id, company_id, user_id, status, session_id) VALUES (:id, :c, :u, 'active', :s)",
      id=connection_id,
      c=w.owner.company_id,
      u=w.owner.user_id,
      s=str(uuid4()),
    )
    wrong = await w.cash_account("1931", bank_connection_id=connection_id, external_uid="uid-1")
    await w.transaction(wrong)
    await w.expect_refused(wrong, "bank_connected")

  async def test_the_primary_is_refused_make_another_account_primary_first(self, w: World) -> None:
    primary = await w.cash_account("1930", is_primary=True)
    await w.transaction(primary)
    await w.expect_refused(primary, "primary")

  async def test_invoice_payee_details_keep_the_row(self, w: World) -> None:
    payee = await w.cash_account("1931", invoice_payee=True, bankgiro="5050-1055")
    await w.transaction(payee)
    assert await w.expect_refused(payee, "in_use") == {"ok": False, "reason": "in_use", "dependencies": ["invoice-configuration"]}

  async def test_posted_lines_on_its_ledger_keep_the_row(self, w: World) -> None:
    wrong = await w.cash_account("1931")
    await w.posted_entry([("1931", 500, 0), ("2081", 0, 500)])
    await w.transaction(wrong)
    assert await w.expect_refused(wrong, "ledger_history") == {"ok": False, "reason": "ledger_history", "ledger_account": "1931"}

  async def test_another_companys_account_is_not_found_and_another_companys_id_is_forbidden(self, w: World) -> None:
    other = await seed_company(w.session)
    theirs = str(uuid4())
    await w.sql(
      "INSERT INTO cash_accounts(id, company_id, ledger_account, currency, source) VALUES (:id, :c, '1931', 'SEK', 'manual')", id=theirs, c=other.company_id
    )
    await w.expect_refused(theirs, "not_found")
    await as_user(w.session, w.owner.user_id)
    assert (await refusal(w.session, w.remove(theirs, company_id=other.company_id))).code == "42501"
    await as_service(w.session)
    assert len(await rows(w.session, "SELECT id FROM cash_accounts WHERE id = :id", id=theirs)) == 1

  @pytest.mark.parametrize("role", ["member", "viewer"])
  async def test_a_member_or_viewer_is_refused(self, w: World, role: str) -> None:
    wrong = await w.cash_account("1931")
    await w.transaction(wrong)
    user_id = await insert_user(w.session)
    await insert_company_member(w.session, w.owner.company_id, user_id, role)
    await as_user(w.session, user_id)
    for dry_run in (True, False):
      assert (await refusal(w.session, w.remove(wrong, dry_run=dry_run))).code == "42501"

  async def test_a_session_caller_cannot_name_another_actor(self, w: World) -> None:
    wrong = await w.cash_account("1931")
    stranger = await insert_user(w.session)
    await as_user(w.session, stranger)
    # p_user_id is ignored for a session caller: the stranger is its own actor.
    assert (await refusal(w.session, w.remove(wrong, user_id=w.owner.user_id))).code == "42501"
