"""Port of tests/pg/bulk-book-transactions.pg.test.ts (12) and tests/pg/bulk-book-transactions-service-actor.pg.test.ts
(6): the bulk_book_transactions RPC (api.transactions.bulk_book, the samlingsverifikat drafted and committed through
api.bookkeeping.engine).

Accounted's withUserContext is a signed-in user in the session context (pg_world.as_user); runAsServiceRole is the
context without a user (as_service). Two cases of the service-actor suite differ by design (DECISIONS banking.api.02,
banking.tests.01):
- "ignores p_user_id when there is no JWT context at all" is a strict xfail with Accounted's expected
  BULK_BOOK_UNAUTHORIZED: Fortknox has no caller without a context, and every context without a signed-in user is the
  service door, where the asserted user is honoured.
- "keeps least-privilege grants and drops the 4-arg overload" asserts what replaced the grants and the overload: no SQL
  function of that name is left for a database caller (PLAN 4.1 steps 4 and 5), and the Python port's user_id defaults
  to None, so the 4-argument call shape still works (the next case).
"""

import inspect
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.banking.pg_world import as_service, as_user, rows, scalar
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, insert_user, post, seed_company
from api.transactions.bulk_book import bulk_book_transactions_rpc
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CHART = [
  ("1510", "Kundfordringar", 1, "asset", "debit"),
  ("1930", "Bankkonto", 1, "asset", "debit"),
  ("2440", "Leverantörsskulder", 2, "liability", "credit"),
  ("2611", "Utgående moms 25%", 2, "liability", "credit"),
  ("3001", "Försäljning 25% moms", 3, "revenue", "credit"),
  ("3960", "Valutakursvinster", 3, "revenue", "credit"),
  ("5800", "Resekostnader", 5, "expense", "debit"),
  ("7960", "Valutakursförluster", 7, "expense", "debit"),
]


async def seed_tenant(session: AsyncSession, chart: list[tuple[str, str, int, str, str]] = CHART) -> Seeded:
  """A user, their company (owner) with a 2026 period, and the chart accounts the entries touch (the RPC checks every
  line against the active chart)."""
  s = await seed_company(session)
  for number, name, cls, atype, nbal in chart:
    await session.execute(
      text("""INSERT INTO chart_of_accounts(user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_active)
              VALUES (:u, :c, :n, :name, :cls, :t, :nb, true)"""),
      {"u": s.user_id, "c": s.company_id, "n": number, "name": name, "cls": cls, "t": atype, "nb": nbal},
    )
  return s


async def insert_transaction(session: AsyncSession, s: Seeded, amount: int, tx_date: str = "2026-06-05", description: str = "Bank tx") -> UUID:
  tx = uuid4()
  await session.execute(
    text("""INSERT INTO transactions(id, user_id, company_id, date, description, amount, currency, category)
            VALUES (:id, :u, :c, CAST(CAST(:d AS text) AS date), :desc, :a, 'SEK', 'uncategorized')"""),
    {"id": tx, "u": s.user_id, "c": s.company_id, "d": tx_date, "desc": description, "a": amount},
  )
  return tx


async def bulk_book(
  session: AsyncSession, tx_ids: list[UUID], existing: UUID | None, new_entry: dict[str, Any] | None, company_id: UUID, *user: UUID | None
) -> dict[str, Any]:
  return await bulk_book_transactions_rpc(session, tx_ids, existing, new_entry, company_id, *user)


def entry(*lines: tuple[str, int, int], description: str = "Test", **line_extra: str) -> dict[str, Any]:
  return {
    "description": description,
    "lines": [{"account_number": n, "debit_amount": d, "credit_amount": c, "currency": "SEK", **line_extra} for n, d, c in lines],
  }


async def manual_posted(session: AsyncSession, s: Seeded, lines: list[tuple[str, int, int]], description: str = "Manual") -> UUID:
  """A posted manual verifikat inserted as draft, given its lines, then flipped to posted (number 1, series A)."""
  je = uuid4()
  await session.execute(
    text("""INSERT INTO journal_entries(id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type,
              status)
            VALUES (:id, :u, :c, :p, 1, 'A', '2026-06-05', :d, 'manual', 'draft')"""),
    {"id": je, "u": s.user_id, "c": s.company_id, "p": s.fiscal_period_id, "d": description},
  )
  for number, debit, credit in lines:
    await session.execute(
      text("INSERT INTO journal_entry_lines(journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:id, :n, :d, :c)"),
      {"id": je, "n": number, "d": debit, "c": credit},
    )
  await post(session, je)
  return je


async def insert_document_for_tx(session: AsyncSession, s: Seeded, tx: UUID, file_name: str = "receipt.pdf") -> UUID:
  doc = uuid4()
  await session.execute(
    text("""INSERT INTO document_attachments(id, user_id, company_id, storage_path, file_name, sha256_hash)
            VALUES (:id, :u, :c, :path, :name, :sha)"""),
    {"id": doc, "u": s.user_id, "c": s.company_id, "path": f"test/{doc}.pdf", "name": file_name, "sha": doc.hex.ljust(64, "0")},
  )
  await session.execute(text("UPDATE transactions SET document_id = :d WHERE id = :t"), {"d": doc, "t": tx})
  return doc


class TestCreateNew:
  async def test_builds_a_single_combined_verifikat_from_caller_supplied_lines(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    txs = [await insert_transaction(session, s, a) for a in (100, 200, 300)]
    new_entry = {
      "description": "Samlingsverifikation kiosk 2026-06-05",
      "lines": [
        {"account_number": "1930", "debit_amount": 600, "credit_amount": 0, "currency": "SEK", "line_description": "Inbetalningar Swish"},
        {"account_number": "3001", "debit_amount": 0, "credit_amount": 480, "currency": "SEK", "line_description": "Försäljning"},
        {"account_number": "2611", "debit_amount": 0, "credit_amount": 120, "currency": "SEK", "line_description": "Utgående moms 25%"},
      ],
    }
    await as_user(session, s.user_id)
    result = await bulk_book(session, txs, None, new_entry, s.company_id)
    assert result["ok"] is True
    assert result["mode"] == "create_new"
    assert result["journal_entry_id"]
    assert result["linked_tx_count"] == 3
    assert result["tx_sum"] == 600

    lines = await rows(
      session,
      "SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :je ORDER BY sort_order",
      je=result["journal_entry_id"],
    )
    assert len(lines) == 3
    assert next(line for line in lines if line["account_number"] == "1930")["debit_amount"] == Decimal("600")

    links = await rows(
      session, "SELECT allocated_amount, transaction_id FROM transaction_voucher_links WHERE journal_entry_id = :je", je=result["journal_entry_id"]
    )
    assert len(links) == 3
    assert {link["transaction_id"] for link in links} == set(txs)

    # For N>1, transactions.journal_entry_id is NOT set on the individual rows.
    tx1 = (await rows(session, "SELECT journal_entry_id, is_business FROM transactions WHERE id = :id", id=txs[0]))[0]
    assert tx1["journal_entry_id"] is None
    assert tx1["is_business"] is True

  async def test_rejects_bulk_book_date_mismatch_when_txs_span_multiple_dates(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    txs = [await insert_transaction(session, s, 100, "2026-06-05"), await insert_transaction(session, s, 100, "2026-06-06")]
    await as_user(session, s.user_id)
    result = await bulk_book(session, txs, None, entry(("1930", 200, 0), ("3001", 0, 200)), s.company_id)
    assert (result["ok"], result["code"]) == (False, "BULK_BOOK_DATE_MISMATCH")

  async def test_rejects_bulk_book_direction_mismatch_when_income_and_expense_txs_are_mixed(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    txs = [await insert_transaction(session, s, 100), await insert_transaction(session, s, -100)]
    await as_user(session, s.user_id)
    result = await bulk_book(session, txs, None, entry(("1930", 0, 0)), s.company_id)
    assert (result["ok"], result["code"]) == (False, "BULK_BOOK_DIRECTION_MISMATCH")

  async def test_rejects_bulk_book_amount_mismatch_when_bank_line_net_does_not_equal_tx_sum(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    txs = [await insert_transaction(session, s, 100), await insert_transaction(session, s, 200)]
    await as_user(session, s.user_id)
    # Caller claims 500 SEK net on 1930 but txs sum to 300.
    result = await bulk_book(session, txs, None, entry(("1930", 500, 0), ("3001", 0, 500)), s.company_id)
    assert (result["ok"], result["code"]) == (False, "BULK_BOOK_AMOUNT_MISMATCH")

  async def test_rejects_bulk_book_unbalanced_when_debits_do_not_equal_credits(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    txs = [await insert_transaction(session, s, 100)]
    await as_user(session, s.user_id)
    result = await bulk_book(session, txs, None, entry(("1930", 100, 0), ("3001", 0, 90)), s.company_id)
    assert (result["ok"], result["code"]) == (False, "BULK_BOOK_UNBALANCED")


class TestLinkExisting:
  async def test_links_n_txs_to_an_already_posted_day_summary_verifikat(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    txs = [await insert_transaction(session, s, 100), await insert_transaction(session, s, 200)]
    je = await manual_posted(session, s, [("1930", 300, 0), ("3001", 0, 240), ("2611", 0, 60)], "Manual dagssumma")
    await as_user(session, s.user_id)
    result = await bulk_book(session, txs, je, None, s.company_id)
    assert result["ok"] is True
    assert result["mode"] == "link_existing"
    assert str(result["journal_entry_id"]) == str(je)
    assert result["linked_tx_count"] == 2
    # No new JE was created: only junction rows.
    assert len(await rows(session, "SELECT transaction_id FROM transaction_voucher_links WHERE journal_entry_id = :je", je=je)) == 2

  async def test_rejects_link_with_bulk_book_amount_mismatch_when_bank_net_does_not_equal_tx_sum(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    txs = [await insert_transaction(session, s, 100), await insert_transaction(session, s, 200)]
    je = await manual_posted(session, s, [("1930", 400, 0), ("3001", 0, 400)])
    await as_user(session, s.user_id)
    result = await bulk_book(session, txs, je, None, s.company_id)
    assert (result["ok"], result["code"]) == (False, "BULK_BOOK_AMOUNT_MISMATCH")

  async def test_rejects_bulk_book_unauthorized_when_caller_is_not_a_company_member(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    txs = [await insert_transaction(session, s, 100)]
    outsider = await insert_user(session)
    await as_user(session, outsider)
    result = await bulk_book(session, txs, None, entry(("1930", 100, 0), ("3001", 0, 100)), s.company_id)
    assert (result["ok"], result["code"]) == (False, "BULK_BOOK_UNAUTHORIZED")


class TestDocumentInheritance:
  async def test_copies_each_constituent_tx_document_onto_the_combined_new_verifikat(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    txs = [await insert_transaction(session, s, a) for a in (100, 200, 300)]
    doc1 = await insert_document_for_tx(session, s, txs[0], "kvitto-1.pdf")
    doc2 = await insert_document_for_tx(session, s, txs[1], "kvitto-2.pdf")
    # txs[2] intentionally without a doc: the RPC should not break and should report docs_linked = 2 (not 3).
    await as_user(session, s.user_id)
    result = await bulk_book(session, txs, None, entry(("1930", 600, 0), ("3001", 0, 480), ("2611", 0, 120)), s.company_id)
    assert result["ok"] is True
    assert result["docs_linked"] == 2
    docs = await rows(session, "SELECT id, journal_entry_id FROM document_attachments WHERE id = ANY(:ids) ORDER BY id", ids=[doc1, doc2])
    assert len(docs) == 2
    # Both docs now point at the new verifikat: verifikationsunderlag per BFL 5 kap 6§ + BFNAR 2013:2 kap 4.
    for row in docs:
      assert str(row["journal_entry_id"]) == str(result["journal_entry_id"])

  async def test_copies_docs_onto_an_existing_posted_verifikat(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    txs = [await insert_transaction(session, s, 100), await insert_transaction(session, s, 200)]
    doc1 = await insert_document_for_tx(session, s, txs[0])
    doc2 = await insert_document_for_tx(session, s, txs[1])
    je = await insert_posted_journal_entry(
      session,
      s,
      voucher_number=1,
      entry_date=date(2026, 6, 5),
      description="Manual day summary",
      source_type="manual",
      lines=[Line("1930", 300, 0), Line("3001", 0, 240), Line("2611", 0, 60)],
    )
    await as_user(session, s.user_id)
    result = await bulk_book(session, txs, je, None, s.company_id)
    assert result["ok"] is True
    assert result["mode"] == "link_existing"
    assert result["docs_linked"] == 2
    for row in await rows(session, "SELECT journal_entry_id FROM document_attachments WHERE id = ANY(:ids)", ids=[doc1, doc2]):
      assert row["journal_entry_id"] == je


class TestManualLinesPath:
  async def test_accepts_user_built_lines_and_commits_the_combined_verifikat(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    txs = [await insert_transaction(session, s, -400), await insert_transaction(session, s, -400)]
    manual_entry = {
      "description": "Resekostnader 2026-06-05 (manuell)",
      "lines": [
        {"account_number": "5800", "debit_amount": 800, "credit_amount": 0, "currency": "SEK", "line_description": "Tåg + taxi"},
        {"account_number": "1930", "debit_amount": 0, "credit_amount": 800, "currency": "SEK", "line_description": "Företagskontot"},
      ],
    }
    await as_user(session, s.user_id)
    result = await bulk_book(session, txs, None, manual_entry, s.company_id)
    assert result["ok"] is True
    assert result["mode"] == "create_new"
    assert result["linked_tx_count"] == 2
    assert result["tx_sum"] == -800
    # Exactly the 2 user-supplied lines (no template expansion artifacts).
    lines = await rows(
      session,
      "SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :je ORDER BY sort_order",
      je=result["journal_entry_id"],
    )
    assert len(lines) == 2
    assert (lines[0]["account_number"], lines[0]["debit_amount"]) == ("5800", Decimal("800"))
    assert (lines[1]["account_number"], lines[1]["credit_amount"]) == ("1930", Decimal("800"))

  async def test_rejects_unbalanced_manual_lines(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    txs = [await insert_transaction(session, s, -400)]
    await as_user(session, s.user_id)
    result = await bulk_book(session, txs, None, entry(("5800", 500, 0), ("1930", 0, 400)), s.company_id)
    assert (result["ok"], result["code"]) == (False, "BULK_BOOK_UNBALANCED")


# ── tests/pg/bulk-book-transactions-service-actor.pg.test.ts ─────────────────────────────────────────────────────

ACTOR_CHART = [CHART[1], CHART[3], CHART[4]]
NEW_ENTRY = {
  "description": "Dagskassa Swish",
  "lines": [
    {"account_number": "1930", "debit_amount": 600, "credit_amount": 0, "currency": "SEK", "line_description": "Inbetalningar Swish"},
    {"account_number": "3001", "debit_amount": 0, "credit_amount": 480, "currency": "SEK", "line_description": "Försäljning"},
    {"account_number": "2611", "debit_amount": 0, "credit_amount": 120, "currency": "SEK", "line_description": "Utgående moms 25%"},
  ],
}


async def actor_tenant(session: AsyncSession) -> tuple[Seeded, list[UUID]]:
  s = await seed_tenant(session, ACTOR_CHART)
  txs = [await insert_transaction(session, s, a, description="Swish inbetalning") for a in (250, 350)]
  return s, txs


class TestBulkBookTransactionsServiceActor:
  async def test_commits_for_a_service_role_caller_with_p_user_id_of_a_member_and_attributes_the_verifikat_to_that_user(self, session: AsyncSession) -> None:
    s, txs = await actor_tenant(session)
    await as_service(session)
    result = await bulk_book(session, txs, None, NEW_ENTRY, s.company_id, s.user_id)
    assert result["ok"] is True
    assert result["journal_entry_id"]
    assert result["linked_tx_count"] == 2
    je = (await rows(session, "SELECT user_id, status FROM journal_entries WHERE id = :id", id=result["journal_entry_id"]))[0]
    assert (je["user_id"], je["status"]) == (s.user_id, "posted")

  async def test_still_rejects_a_service_role_caller_that_passes_no_p_user_id(self, session: AsyncSession) -> None:
    s, txs = await actor_tenant(session)
    await as_service(session)
    result = await bulk_book(session, txs, None, NEW_ENTRY, s.company_id, None)
    assert (result["ok"], result["code"]) == (False, "BULK_BOOK_UNAUTHORIZED")

  async def test_ignores_a_spoofed_p_user_id_from_an_authenticated_non_member(self, session: AsyncSession) -> None:
    s, txs = await actor_tenant(session)
    stranger = await insert_user(session)
    await as_user(session, stranger)
    result = await bulk_book(session, txs, None, NEW_ENTRY, s.company_id, s.user_id)
    assert (result["ok"], result["code"]) == (False, "BULK_BOOK_UNAUTHORIZED")

  @pytest.mark.xfail(
    strict=True,
    reason="A context without a signed-in user is the service door, where the asserted user is honoured (DECISIONS banking.api.02)",
  )
  async def test_ignores_p_user_id_when_there_is_no_jwt_context_at_all(self, session: AsyncSession) -> None:
    s, txs = await actor_tenant(session)
    result = await bulk_book(session, txs, None, NEW_ENTRY, s.company_id, s.user_id)
    assert (result["ok"], result.get("code")) == (False, "BULK_BOOK_UNAUTHORIZED")

  async def test_keeps_the_4_arg_call_shape_working_for_authenticated_members(self, session: AsyncSession) -> None:
    s, txs = await actor_tenant(session)
    await as_user(session, s.user_id)
    result = await bulk_book_transactions_rpc(session, txs, None, NEW_ENTRY, s.company_id)
    assert result["ok"] is True

  async def test_keeps_least_privilege_grants_and_drops_the_4_arg_overload(self, session: AsyncSession) -> None:
    assert (
      await scalar(
        session,
        "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'public' AND p.proname = 'bulk_book_transactions'",
      )
      == 0
    )
    assert inspect.signature(bulk_book_transactions_rpc).parameters["user_id"].default is None
