"""Database-backed cases for the early ports of service.ts, items.ts, signoff.ts / signoff-store.ts, residual.ts and
skattekonto-reconciliation.ts (their own test files are reconciliation.api.02/.03's). The route tests replace these
services; these run their SQL on real rows. Other modules' stubbed helpers run their TS bodies
(tests/reconciliation/fakes.py); the stubbed report and invoicing readers fail, which the services' own catch blocks
absorb as the TS's did."""

import json
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import pytest
from api.reconciliation import accounts, items, residual, signoff
from api.reconciliation import skattekonto_reconciliation as skattekonto
from api.reconciliation.signoff import ReconciliationSignoffError
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, insert_transaction
from api.tests.reconciliation.fakes import MatchLog, install_fakes
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TODAY = "2026-06-30"


@pytest.fixture
def match_log(monkeypatch: pytest.MonkeyPatch) -> MatchLog:
  return install_fakes(monkeypatch)


async def primary_cash_account(session: AsyncSession, s: Seeded, ledger: str = "1930") -> str:
  cid = uuid4()
  await session.execute(
    text("""
      INSERT INTO cash_accounts (id, company_id, name, ledger_account, currency, is_primary, enabled, source)
      VALUES (:id, :c, 'Företagskonto', :l, 'SEK', true, true, 'manual')
    """),
    {"id": cid, "c": s.company_id, "l": ledger},
  )
  return str(cid)


async def bank_voucher(session: AsyncSession, s: Seeded, number: int, amount: int, on: date) -> UUID:
  lines = (
    (Line("1930", debit_amount=amount), Line("3001", credit_amount=amount))
    if amount > 0
    else (Line("1930", credit_amount=-amount), Line("5010", debit_amount=-amount))
  )
  return await insert_posted_journal_entry(session, s, voucher_number=number, entry_date=on, lines=lines)


class TestAccountsAndItems:
  async def test_lists_the_bank_account_with_its_status_and_the_items_behind_it(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    cash = await primary_cash_account(session, tenant)
    je = await bank_voucher(session, tenant, 1, 1000, date(2026, 6, 1))
    await insert_transaction(
      session, tenant.company_id, tenant.user_id, amount=1000, transaction_date=date(2026, 6, 1), journal_entry_id=je, cash_account_id=UUID(cash)
    )
    open_tx = await insert_transaction(session, tenant.company_id, tenant.user_id, amount=-75, transaction_date=date(2026, 6, 10), cash_account_id=UUID(cash))

    listed = await accounts.list_reconciliation_accounts(session, tenant.company_id, today=TODAY)
    assert [a["account_key"] for a in listed] == [f"bank:{cash}"]
    bank_row = listed[0]
    assert (bank_row["name"], bank_row["source"]["type"], bank_row["signed_off_through"]) == ("Företagskonto", "manual", None)
    assert bank_row["status"]["state"] in ("open", "stale")
    assert bank_row["status"]["open_counts"]["unmatched_external"] == 1

    status = await accounts.get_account_status(session, tenant.company_id, f"bank:{cash}", today=TODAY)
    assert status is not None
    assert (status["ledger_balance"], status["difference"], status["counts"]["matched"]) == (Decimal(1000), Decimal(-75), 1)
    assert [line["key"] for line in status["bridge"]] == ["bank_transactions", "unmatched_external", "unmatched_ledger", "ledger_balance"]
    assert status["signoff"] is None

    result = await items.list_account_items(session, tenant.company_id, f"bank:{cash}", window_from="2026-01-01", window_to=TODAY)
    assert result is not None
    assert [(i["bucket"], i["item_id"]) for i in result["items"]] == [("unmatched_external", str(open_tx)), ("matched", result["items"][1]["item_id"])]
    assert result["items"][1]["linked_entry"]["voucher_number"] == 1
    assert (result["total_count"], result["has_more"]) == (2, False)

  async def test_an_account_with_no_bank_row_is_never_reconciled(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    cash = await primary_cash_account(session, tenant)
    status = await accounts.get_account_status(session, tenant.company_id, f"bank:{cash}", today=TODAY)
    assert status is not None
    assert (status["is_reconciled"], status["difference"], status["bank"]["no_bank_rows"]) == (False, Decimal(0), True)

  async def test_unknown_accounts_answer_none(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    assert await accounts.get_account_status(session, tenant.company_id, f"bank:{uuid4()}", today=TODAY) is None
    assert await items.list_account_items(session, tenant.company_id, f"bank:{uuid4()}") is None
    assert await accounts.get_account_status(session, tenant.company_id, "nope") is None


class TestSignoff:
  async def test_refuses_an_unexplained_difference_then_signs_with_a_note_and_reopens(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    cash = await primary_cash_account(session, tenant)
    je = await bank_voucher(session, tenant, 1, 1000, date(2026, 6, 1))
    tx = await insert_transaction(session, tenant.company_id, tenant.user_id, amount=990, transaction_date=date(2026, 6, 1), cash_account_id=UUID(cash))
    # A link whose amounts disagree: nothing is unmatched, so the -10 is unexplained.
    await session.execute(text("UPDATE transactions SET journal_entry_id = :je, reconciliation_method = 'manual' WHERE id = :t"), {"je": je, "t": tx})
    key = f"bank:{cash}"
    with pytest.raises(ReconciliationSignoffError) as refused:
      await signoff.sign_off_account(session, tenant.company_id, tenant.user_id, key, {"through_date": "2026-06-30"}, today=TODAY)
    details = refused.value.details or {}
    assert (refused.value.code, details["unexplained_difference"]) == ("NOT_RECONCILED", Decimal(-10))
    # The bank reported no balance, so the comparison beside the refusal warns of that.
    assert (details["bank_balance"]["bank_balance"], details["warning"]["code"]) == (None, "NO_BANK_BALANCE")
    forced = await signoff.sign_off_account(
      session, tenant.company_id, tenant.user_id, key, {"through_date": "2026-06-30", "force": True, "note": "Avgift"}, today=TODAY
    )
    assert forced is not None
    assert (forced["signoff"]["unexplained_difference"], forced["signoff"]["note"]) == (Decimal(-10), "Avgift")

  async def test_signs_a_reconciled_account_and_reopens_it(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    cash = await primary_cash_account(session, tenant)
    je = await bank_voucher(session, tenant, 1, 1000, date(2026, 6, 1))
    tx = await insert_transaction(session, tenant.company_id, tenant.user_id, amount=1000, transaction_date=date(2026, 6, 1), cash_account_id=UUID(cash))
    await session.execute(text("UPDATE transactions SET journal_entry_id = :je, reconciliation_method = 'manual' WHERE id = :t"), {"je": je, "t": tx})
    key = f"bank:{cash}"
    preview = await signoff.sign_off_account(session, tenant.company_id, tenant.user_id, key, {"through_date": "2026-06-30"}, dry_run=True, today=TODAY)
    assert preview is not None and preview["dry_run"] is True
    assert preview["would_sign"]["is_reconciled"] is True

    done = await signoff.sign_off_account(session, tenant.company_id, tenant.user_id, key, {"through_date": "2026-06-30", "note": " ok "}, today=TODAY)
    assert done is not None and done["dry_run"] is False
    signed = done["signoff"]
    assert (signed["through_date"], signed["note"], signed["signed_by"]) == ("2026-06-30", "ok", str(tenant.user_id))

    with pytest.raises(ReconciliationSignoffError) as again:
      await signoff.sign_off_account(session, tenant.company_id, tenant.user_id, key, {"through_date": "2026-06-30"}, today=TODAY)
    assert again.value.code == "ALREADY_SIGNED_OFF"

    status = await accounts.get_account_status(session, tenant.company_id, key, today=TODAY)
    assert status is not None and status["signoff"]["id"] == signed["id"]

    reopened = await signoff.reopen_signoff(session, tenant.company_id, tenant.user_id, key, signed["id"], reason="fel datum")
    assert reopened is not None and (reopened["reopened_by"], reopened["reopen_reason"]) == (str(tenant.user_id), "fel datum")
    with pytest.raises(ReconciliationSignoffError) as twice:
      await signoff.reopen_signoff(session, tenant.company_id, tenant.user_id, key, signed["id"])
    assert twice.value.code == "ALREADY_REOPENED"

  async def test_date_rules(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    key = f"bank:{await primary_cash_account(session, tenant)}"
    for through, code in (("2026-02-32", "INVALID_DATE"), ("2026-07-01", "DATE_IN_FUTURE")):
      with pytest.raises(ReconciliationSignoffError) as raised:
        await signoff.sign_off_account(session, tenant.company_id, tenant.user_id, key, {"through_date": through}, today=TODAY)
      assert raised.value.code == code
    with pytest.raises(ReconciliationSignoffError) as forced:
      await signoff.sign_off_account(session, tenant.company_id, tenant.user_id, key, {"through_date": "2026-06-30", "force": True}, today=TODAY)
    assert forced.value.code == "NOTE_REQUIRED"


class TestResidual:
  async def test_previews_and_books_a_bank_fee_and_links_the_row(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    cash = await primary_cash_account(session, tenant)
    je = await bank_voucher(session, tenant, 900, -500, date(2026, 6, 1))  # clear of the engine's voucher sequence
    tx = await insert_transaction(session, tenant.company_id, tenant.user_id, amount=-510, transaction_date=date(2026, 6, 2), cash_account_id=UUID(cash))
    key = f"bank:{cash}"
    body = {"external_ids": [str(tx)], "journal_entry_id": str(je), "kind": "bank_fee"}
    preview = await residual.book_residual_and_link(session, tenant.company_id, tenant.user_id, key, body, dry_run=True)
    assert preview is not None
    would = preview["would_book"]
    assert (would["residual_amount"], would["entry_date"], would["counter_account"]) == (Decimal(-10), "2026-06-02", "6570")
    assert would["lines"] == [
      {"account_number": "6570", "debit_amount": Decimal(10), "credit_amount": Decimal(0)},
      {"account_number": "1930", "debit_amount": Decimal(0), "credit_amount": Decimal(10)},
    ]
    with pytest.raises(residual.ReconciliationResidualError) as wrong_way:
      await residual.book_residual_and_link(session, tenant.company_id, tenant.user_id, key, {**body, "kind": "interest_income"}, dry_run=True)
    assert wrong_way.value.code == "RESIDUAL_DIRECTION"

    booked = await residual.book_residual_and_link(session, tenant.company_id, tenant.user_id, key, body)
    assert booked is not None and booked["dry_run"] is False
    assert booked["applied"] == [{"external_id": str(tx), "journal_entry_id": str(je)}]
    pointer = (await session.execute(text("SELECT journal_entry_id FROM transactions WHERE id = :t"), {"t": tx})).scalar()
    assert str(pointer) == str(je)
    anchor = (
      await session.execute(text("SELECT journal_entry_id, allocated_amount, role FROM transaction_voucher_links WHERE transaction_id = :t"), {"t": tx})
    ).one()
    assert (str(anchor[0]), anchor[1], anchor[2]) == (booked["residual_journal_entry_id"], Decimal(-10), "other")


class TestSkattekontoStatus:
  async def test_bridge_of_a_snapshot_with_one_matched_and_one_unmatched_row(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    je = await insert_posted_journal_entry(
      session, tenant, voucher_number=1, entry_date=date(2026, 5, 12), lines=(Line("1630", debit_amount=1000), Line("1930", credit_amount=1000))
    )
    await session.execute(
      text("""
        INSERT INTO extension_data (company_id, user_id, extension_id, key, value)
        VALUES (:c, :u, 'skatteverket', 'skattekonto_balance_snapshot', CAST(:v AS jsonb))
      """),
      {"c": tenant.company_id, "u": tenant.user_id, "v": json.dumps({"saldo": {"saldoSkatteverket": 700}, "fetchedAt": "2026-06-20T08:00:00Z"})},
    )
    # Without a connection the stored saldo is not compared with (crm#1701).
    await session.execute(
      text("INSERT INTO skatteverket_tokens (user_id, company_id, access_token, expires_at) VALUES (:u, :c, 'x', now())"),
      {"u": tenant.user_id, "c": tenant.company_id},
    )
    for day, amount, linked in (("2026-05-13", 1000, je), ("2026-05-31", -300, None)):
      await session.execute(
        text("""
          INSERT INTO skattekonto_transactions (id, company_id, dedup_key, transaktionsdatum, transaktionstext, belopp_skatteverket, status, journal_entry_id)
          VALUES (:id, :c, :k, :d, 'Händelse', :a, 'booked', :je)
        """),
        {"id": uuid4(), "c": tenant.company_id, "k": f"{day}:{amount}", "d": date.fromisoformat(day), "a": amount, "je": linked},
      )
    result = await skattekonto.get_skattekonto_reconciliation_status(session, tenant.company_id, today=TODAY)
    assert result is not None
    status = result.status
    assert (status["external_balance"], status["ledger_balance"], status["difference"]) == (Decimal(700), Decimal(1000), Decimal(-300))
    assert status["unexplained_difference"] == 0
    assert status["counts"] == {"proposed": 0, "unmatched_external": 1, "unmatched_ledger": 0, "matched": 1, "ignored": 0}
    assert (status["as_of"], status["stale"]) == ("2026-06-20T08:00:00.000Z", True)
    assert [i["amount"] for i in result.items["unmatched_external"]] == [Decimal(-300)]


class TestRoutesEndToEnd:
  """The Konton page's read and the bank status through route, service and JSON, unmocked."""

  async def test_get_accounts_lists_the_bank_account(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, match_log: MatchLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(accounts, "today_iso_stockholm", lambda: TODAY)
    cash = await primary_cash_account(session, tenant)
    await insert_transaction(session, tenant.company_id, tenant.user_id, amount=-75, transaction_date=date(2026, 6, 10), cash_account_id=UUID(cash))
    res = await client.get("/reconciliation/accounts")
    assert res.status_code == 200
    listed = res.json()["data"]["accounts"]
    # reports' trial balance is a stub: the manual group is absent, the bank account is listed.
    assert [a["account_key"] for a in listed] == [f"bank:{cash}"]
    assert listed[0]["status"]["open_counts"]["unmatched_external"] == 1
