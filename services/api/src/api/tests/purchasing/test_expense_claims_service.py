"""Port of src/lib/expenses/__tests__/expense-claims-service.test.ts over api.expenses.claims_service.

The TS mocked the engine (createJournalEntry, findFiscalPeriod, reverseEntry), linkToJournalEntry, Riksbanken, the
payslip lookup and the Supabase client with queued results. Here the service runs against real rows and the real
engine, so a queued result is the state that produces it: the company's entity type, an employee row, a document
anchored to an older verifikat, a salary line on a payslip, an entry already reversed. Three seams stay mocked as the
TS mocked them: Riksbanken's fetchExchangeRate, the create_expense_payout_batch RPC where a case asserts what the
service sends it or echoes what it answers, and findPayslipLineForClaim where a case needs a lookup that throws or a
payslip past draft. A case asserting what was handed to createJournalEntry wraps the real engine to see it."""

from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.agent import service as agent
from api.bookkeeping import engine, storno_service
from api.expenses import claims_service, payout_batch_rpc
from api.expenses.claims_service import Failure, create_payout_batch, delete_expense_claim, register_expense_claim
from api.models.user import User
from api.salary import invalidate_calculation
from api.salary import service as salary_service
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import insert_document, insert_inbox_item, refuse
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.integrity.test_pg_utlagg_via_lon import insert_line, insert_run, insert_sre
from api.tests.ledger.conftest import insert_period
from api.tests.purchasing.test_expense_claim_routes import insert_claim
from api.tests.purchasing.test_mileage_routes import insert_employee
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ACCOUNTS = ("5410", "5810", "6110", "6540", "4531", "4535", "4545", "4598", "6541", "6992", "2641", "2645", "2614", "2893", "2820", "2018", "1930", "1935")


@pytest_asyncio.fixture
async def period(session: AsyncSession, company: UUID, user: User) -> UUID:
  """findFiscalPeriod answers this year; the chart holds every account the cases book."""
  period_id = await insert_period(session, company, user.id)
  await insert_accounts(session, company, user.id, *ACCOUNTS)
  return period_id


class Journal:
  """createJournalEntry seen through the real engine: the inputs it was handed."""

  def __init__(self) -> None:
    self.inputs: list[dict[str, Any]] = []
    self.fail: BaseException | None = None


@pytest.fixture
def journal(monkeypatch: pytest.MonkeyPatch) -> Journal:
  seen = Journal()
  real = engine.create_journal_entry

  async def create(session: Any, company_id: Any, user_id: Any, input_: dict[str, Any], *args: Any) -> Any:
    seen.inputs.append(input_)
    if seen.fail is not None:
      raise seen.fail
    return await real(session, company_id, user_id, input_, *args)

  monkeypatch.setattr(engine, "create_journal_entry", create)
  return seen


@pytest.fixture
def rates(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  """fetchExchangeRate mocked: calls[0] is the answer; the rest are the calls."""
  calls: list[Any] = [None]

  async def fetch(*args: Any) -> Any:
    calls.append(args)
    return calls[0]

  monkeypatch.setattr(claims_service, "fetch_exchange_rate", fetch)
  return calls


@contextmanager
def recorded(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
  """The statements the session ran inside the block."""
  statements: list[str] = []
  real = session.execute

  async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
    statements.append(str(statement))
    return await real(statement, *args, **kwargs)

  monkeypatch.setattr(session, "execute", execute)
  try:
    yield statements
  finally:
    monkeypatch.setattr(session, "execute", real)


async def entry_lines(session: AsyncSession, entry_id: Any) -> list[tuple[str, Decimal, Decimal]]:
  rows = await session.execute(
    text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(:je AS uuid) ORDER BY sort_order"),
    {"je": str(entry_id)},
  )
  return [(a, d, c) for a, d, c in rows]


async def count(session: AsyncSession, table: str, company: UUID) -> int:
  return int((await session.execute(text(f"SELECT count(*) FROM {table} WHERE company_id = :c"), {"c": company})).scalar_one())


async def claim_row(session: AsyncSession, claim_id: Any) -> dict[str, Any] | None:
  row = (await session.execute(text("SELECT * FROM expense_claims WHERE id = CAST(:id AS uuid)"), {"id": str(claim_id)})).mappings().first()
  return dict(row) if row is not None else None


CLAIM = {
  "description": "USB-hubb",
  "expense_date": "2026-09-01",
  "amount": 500,
  "vat_amount": 100,
  "currency": "SEK",
  "expense_account": "5410",
  "claimant_name": "Joakim Hansson",
}


async def document_link(session: AsyncSession, document: UUID) -> tuple[str | None, str | None, Any]:
  row = (
    await session.execute(text("SELECT journal_entry_id::text, link_basis, link_evidence FROM document_attachments WHERE id = :id"), {"id": document})
  ).one()
  return row[0], row[1], row[2]


async def item_pointer(session: AsyncSession, inbox_item: UUID) -> str | None:
  return (await session.execute(text("SELECT created_journal_entry_id::text FROM invoice_inbox_items WHERE id = :id"), {"id": inbox_item})).scalar_one()


async def store_vat_row(session: AsyncSession, company: UUID, account: str, treatment: str | None, rate: float | None) -> None:
  await session.execute(
    text("UPDATE chart_of_accounts SET default_vat_treatment = :t, default_vat_rate = :r WHERE company_id = :c AND account_number = :a"),
    {"t": treatment, "r": None if rate is None else Decimal(str(rate)), "c": company, "a": account},
  )


TONER = {**CLAIM, "description": "Toner", "expense_date": "2026-11-16", "amount": 329, "vat_amount": 65.8, "claimant_name": "Joakim"}
RECEIPT = {**CLAIM, "description": "Kvitto", "amount": 100, "vat_amount": 0, "claimant_name": "Joakim"}


def ok(result: Any) -> dict[str, Any]:
  assert not isinstance(result, Failure), result
  return result


# ── registerExpenseClaim ───────────────────────────────────────────────────────────────────────────────────────────


class TestRegisterExpenseClaim:
  async def test_books_an_enskild_firma_owner_claim_on_2018_egen_insattning(self, session: AsyncSession, company: UUID, user: User, period: UUID) -> None:
    await session.execute(text("UPDATE companies SET entity_type = 'enskild_firma' WHERE id = :c"), {"c": company})
    claim = ok(await register_expense_claim(session, company, user.id, CLAIM))
    assert ("2018", Decimal(0), Decimal("500.00")) in await entry_lines(session, claim["journal_entry_id"])
    assert claim["liability_account"] == "2018"

  async def test_books_an_sek_owner_claim_cost_plus_vat_debit_liability_credit(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, journal: Journal
  ) -> None:
    claim = ok(await register_expense_claim(session, company, user.id, CLAIM))
    assert journal.inputs[0]["source_type"] == "expense_claim"
    assert await entry_lines(session, claim["journal_entry_id"]) == [
      ("5410", Decimal("400.00"), Decimal(0)),
      ("2641", Decimal("100.00"), Decimal(0)),
      ("2893", Decimal(0), Decimal("500.00")),
    ]

  async def test_defaults_an_employee_claim_to_liability_2820(self, session: AsyncSession, company: UUID, user: User, period: UUID) -> None:
    employee = await insert_employee(session, company, user, "Sofie", "Persson")
    claim = ok(
      await register_expense_claim(
        session,
        company,
        user.id,
        {**CLAIM, "description": "Tågbiljett", "amount": 250, "vat_amount": 15, "expense_account": "5810", "claimant_name": None, "employee_id": str(employee)},
      )
    )
    assert (await entry_lines(session, claim["journal_entry_id"]))[-1][0] == "2820"
    assert (claim["claimant_name"], claim["liability_account"]) == ("Sofie Persson", "2820")

  async def test_takes_the_claimant_name_from_the_employee_row_ignoring_a_mismatched_one(
    self, session: AsyncSession, company: UUID, user: User, period: UUID
  ) -> None:
    employee = await insert_employee(session, company, user, "Sofie", "Persson")
    claim = ok(await register_expense_claim(session, company, user.id, {**CLAIM, "employee_id": str(employee), "claimant_name": "Någon Annan"}))
    assert (claim["claimant_name"], claim["liability_account"]) == ("Sofie Persson", "2820")

  async def test_converts_foreign_currency_at_the_explicit_rate_vat_included(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, rates: list[Any]
  ) -> None:
    claim = ok(
      await register_expense_claim(
        session,
        company,
        user.id,
        {
          **CLAIM,
          "description": "Plaud Note Pro",
          "expense_date": "2026-08-21",
          "amount": 189.99,
          "vat_amount": 38,
          "currency": "EUR",
          "exchange_rate": 11.0625,
        },
      )
    )
    lines = await entry_lines(session, claim["journal_entry_id"])
    assert lines == [("5410", Decimal("1681.38"), Decimal(0)), ("2641", Decimal("420.38"), Decimal(0)), ("2893", Decimal(0), Decimal("2101.76"))]
    assert rates[1:] == []

  async def test_fails_with_rate_unavailable_when_riksbanken_has_no_rate(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, rates: list[Any]
  ) -> None:
    result = await register_expense_claim(
      session,
      company,
      user.id,
      {**CLAIM, "description": "SaaS", "amount": 20, "vat_amount": 0, "currency": "USD", "expense_account": "6540", "claimant_name": "Joakim"},
    )
    assert result == Failure("RATE_UNAVAILABLE")
    assert await count(session, "journal_entries", company) == 0

  async def test_rejects_vat_at_or_above_the_amount_before_touching_the_database(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    with recorded(session, monkeypatch) as statements:
      result = await register_expense_claim(
        session, company, user.id, {**CLAIM, "description": "x", "amount": 100, "vat_amount": 100, "claimant_name": "Joakim"}
      )
    assert result == Failure("VAT_EXCEEDS_AMOUNT")
    assert statements == []

  async def test_requires_a_claimant_when_no_employee_is_given(self, session: AsyncSession, company: UUID, user: User, period: UUID) -> None:
    result = await register_expense_claim(session, company, user.id, {**CLAIM, "description": "x", "amount": 100, "vat_amount": 0, "claimant_name": None})
    assert result == Failure("CLAIMANT_REQUIRED")

  async def test_returns_employee_not_found_for_an_employee_outside_the_company(self, session: AsyncSession, company: UUID, user: User, period: UUID) -> None:
    other = await make_company(session, user)
    outsider = await insert_employee(session, other, user)
    result = await register_expense_claim(
      session, company, user.id, {**CLAIM, "description": "x", "amount": 100, "vat_amount": 0, "claimant_name": None, "employee_id": str(outsider)}
    )
    assert result == Failure("EMPLOYEE_NOT_FOUND")

  async def test_links_an_unanchored_receipt_document_to_the_new_verifikat(self, session: AsyncSession, company: UUID, user: User, period: UUID) -> None:
    document = await insert_document(session, company, user.id)
    inbox_item = await insert_inbox_item(session, company, user.id)
    claim = ok(
      await register_expense_claim(
        session,
        company,
        user.id,
        {
          **CLAIM,
          "description": "Kvitto",
          "amount": 100,
          "vat_amount": 0,
          "claimant_name": "Joakim",
          "document_id": str(document),
          "inbox_item_id": str(inbox_item),
        },
      )
    )
    assert await document_link(session, document) == (claim["journal_entry_id"], "user_created", None)
    assert await item_pointer(session, inbox_item) == claim["journal_entry_id"]
    assert claim["metadata"] == {"inbox_item_id": str(inbox_item)}

  # crm#2018: an agent staged the claim with inbox_item_id only; the item was marked booked and the verifikat carried no
  # underlag.
  async def test_attaches_the_inbox_items_own_document_when_the_caller_sent_only_inbox_item_id(
    self, session: AsyncSession, company: UUID, user: User, period: UUID
  ) -> None:
    document = await insert_document(session, company, user.id)
    inbox_item = await insert_inbox_item(session, company, user.id, document_id=document)
    claim = ok(await register_expense_claim(session, company, user.id, {**TONER, "inbox_item_id": str(inbox_item)}))
    assert claim["document_id"] == str(document)
    assert await document_link(session, document) == (claim["journal_entry_id"], "user_created", None)

  async def test_attaches_the_inbox_items_document_not_a_different_document_id_sent_with_it(
    self, session: AsyncSession, company: UUID, user: User, period: UUID
  ) -> None:
    document, other = await insert_document(session, company, user.id), await insert_document(session, company, user.id)
    inbox_item = await insert_inbox_item(session, company, user.id, document_id=document)
    claim = ok(await register_expense_claim(session, company, user.id, {**TONER, "document_id": str(other), "inbox_item_id": str(inbox_item)}))
    assert claim["document_id"] == str(document)
    assert (await document_link(session, document))[0] == claim["journal_entry_id"]
    assert (await document_link(session, other))[0] is None

  async def test_links_nothing_for_an_inbox_item_without_a_document_and_no_document_id(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    inbox_item = await insert_inbox_item(session, company, user.id)
    with recorded(session, monkeypatch) as statements:
      claim = ok(await register_expense_claim(session, company, user.id, {**TONER, "amount": 100, "vat_amount": 0, "inbox_item_id": str(inbox_item)}))
    assert claim["document_id"] is None
    assert [s for s in statements if "FROM document_attachments WHERE id" in s] == []
    assert await count(session, "document_attachments", company) == 0

  # accounted#14: the item stamp overwrote any pointer, so the same underlag registered twice kept two posted verifikat.
  async def test_refuses_an_inbox_item_another_verifikat_still_books_before_writing_anything(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, journal: Journal
  ) -> None:
    inbox_item = await insert_inbox_item(session, company, user.id, created_journal_entry_id=await posted_entry(session, company, user))
    result = await register_expense_claim(session, company, user.id, {**RECEIPT, "inbox_item_id": str(inbox_item)})
    assert result == Failure("INBOX_ITEM_BOOKED")
    assert journal.inputs == []
    assert await count(session, "expense_claims", company) == 0

  async def test_refuses_an_utlagg_of_an_item_whose_other_half_is_booked_already_before_writing_anything(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, journal: Journal, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    asked: list[tuple[Any, Any]] = []

    async def refuse_when_pair_booked(_session: Any, company_id: Any, item_id: Any) -> dict[str, Any]:
      asked.append((company_id, item_id))
      return {
        "ok": False,
        "code": "INBOX_ITEM_PAIR_ALREADY_BOOKED",
        "details": {"inbox_item_id": item_id, "sibling_item_id": "item-receipt", "sibling_kind": "receipt", "journal_entry_id": "je-66", "voucher": "A66"},
        "message_sv": "Kvittot från samma köp är redan bokfört på verifikat A66. Lägg till det här underlaget där i stället, så bokförs köpet inte två gånger.",
        "message_en": "The receipt from the same purchase is booked already on voucher A66.",
      }

    monkeypatch.setattr(agent, "refuse_when_pair_booked", refuse_when_pair_booked)
    inbox_item = await insert_inbox_item(session, company, user.id)
    result = await register_expense_claim(session, company, user.id, {**RECEIPT, "inbox_item_id": str(inbox_item)})
    assert isinstance(result, Failure) and result.code == "INBOX_ITEM_PAIR_BOOKED"
    assert result.detail is not None and "A66" in result.detail
    assert asked == [(company, str(inbox_item))]
    assert journal.inputs == []
    assert await count(session, "expense_claims", company) == 0

  async def test_loses_the_claim_to_a_concurrent_registration_reverses_its_verifikat_removes_its_row_attaches_nothing(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    document = await insert_document(session, company, user.id)
    inbox_item = await insert_inbox_item(session, company, user.id)
    winner = await posted_entry(session, company, user)
    real = engine.create_journal_entry
    entries: list[str] = []

    async def stamped_first(*args: Any) -> Any:
      entry = await real(*args)
      entries.append(str(entry["id"]))
      await session.execute(text("UPDATE invoice_inbox_items SET created_journal_entry_id = :je WHERE id = :id"), {"je": winner, "id": inbox_item})
      return entry

    monkeypatch.setattr(engine, "create_journal_entry", stamped_first)
    result = await register_expense_claim(session, company, user.id, {**RECEIPT, "document_id": str(document), "inbox_item_id": str(inbox_item)})
    assert result == Failure("INBOX_ITEM_BOOKED")
    status, reversed_by = await entry_status(session, entries[0])
    assert status == "reversed" and reversed_by is not None
    assert await count(session, "expense_claims", company) == 0
    assert (await document_link(session, document))[0] is None
    assert await count(session, "document_attachments", company) == 1
    assert await item_pointer(session, inbox_item) == str(winner)

  async def test_replaces_a_stale_pointer_at_a_reversed_verifikat_exactly_that_value(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    document = await insert_document(session, company, user.id)
    first = ok(await register_expense_claim(session, company, user.id, {**RECEIPT, "document_id": str(document)}))
    stale = first["journal_entry_id"]
    ok(await delete_expense_claim(session, company, user.id, first["id"]))
    inbox_item = await insert_inbox_item(session, company, user.id, created_journal_entry_id=UUID(stale))
    options: list[Any] = []
    real = claims_service.claim_inbox_item_for_entry

    async def claim_item(*args: Any) -> Any:
      options.append(args[4])
      return await real(*args)

    monkeypatch.setattr(claims_service, "claim_inbox_item_for_entry", claim_item)
    claim = ok(await register_expense_claim(session, company, user.id, {**RECEIPT, "document_id": str(document), "inbox_item_id": str(inbox_item)}))
    assert [o.expected for o in options] == [stale]
    assert await item_pointer(session, inbox_item) == claim["journal_entry_id"]
    assert (await entry_status(session, claim["journal_entry_id"]))[0] == "posted"

  async def test_copies_an_already_anchored_receipt_instead_of_re_pointing_it_bfl_immutability(
    self, session: AsyncSession, company: UUID, user: User, period: UUID
  ) -> None:
    old_entry = await posted_entry(session, company, user)
    document = await insert_document(session, company, user.id, journal_entry_id=old_entry, file_name="plaud.pdf")
    original = (await session.execute(text("SELECT * FROM document_attachments WHERE id = :id"), {"id": document})).mappings().one()
    claim = ok(
      await register_expense_claim(
        session, company, user.id, {**CLAIM, "description": "Kvitto", "amount": 100, "vat_amount": 0, "claimant_name": "Joakim", "document_id": str(document)}
      )
    )
    copy = (
      (
        await session.execute(
          text("SELECT * FROM document_attachments WHERE company_id = :c AND journal_entry_id = CAST(:je AS uuid)"),
          {"c": company, "je": claim["journal_entry_id"]},
        )
      )
      .mappings()
      .one()
    )
    assert copy["id"] != document
    assert (copy["storage_path"], copy["sha256_hash"]) == (original["storage_path"], original["sha256_hash"])
    assert (copy["link_basis"], copy["link_evidence"]) == ("user_created", None)
    still = (await session.execute(text("SELECT journal_entry_id FROM document_attachments WHERE id = :id"), {"id": document})).scalar_one()
    assert still == old_entry
    stored = await claim_row(session, claim["id"])
    assert stored is not None and stored["document_id"] == copy["id"]

  async def test_books_custom_lines_reverse_charge_converted_at_the_claim_rate(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, journal: Journal
  ) -> None:
    claim = ok(
      await register_expense_claim(
        session,
        company,
        user.id,
        {
          **CLAIM,
          "description": "Plaud Annual",
          "amount": 299.99,
          "vat_amount": 0,
          "currency": "USD",
          "exchange_rate": 10,
          "expense_account": "4531",
          "claimant_name": "Joakim",
          "lines": [
            {"account_number": "4531", "debit_amount": 239.99, "credit_amount": 0},
            {"account_number": "6992", "debit_amount": 60, "credit_amount": 0},
            {"account_number": "2645", "debit_amount": 60, "credit_amount": 0},
            {"account_number": "2614", "debit_amount": 0, "credit_amount": 60},
            {"account_number": "2893", "debit_amount": 0, "credit_amount": 299.99},
          ],
        },
      )
    )
    by_account = {line["account_number"]: line for line in journal.inputs[0]["lines"]}
    assert by_account["2893"]["credit_amount"] == Decimal("2999.9")
    assert abs(float(by_account["4531"]["debit_amount"]) - 2399.9) < 0.05
    assert by_account["2614"]["credit_amount"] == 600
    # Displayed VAT: no 2641 line, so the claim carries zero deductible VAT.
    assert claim["vat_sek"] == 0

  async def test_a_privately_paid_eu_reverse_charge_invoice_posts_its_fiktiv_moms_in_sek_the_person_owed_the_net_crm_1377(
    self, session: AsyncSession, company: UUID, user: User, period: UUID
  ) -> None:
    # The lines build_supplier_invoice_privately_paid_lines hands over for one EUR row on 4535 (which reports ruta 21
    # itself, so no basis pair).
    claim = ok(
      await register_expense_claim(
        session,
        company,
        user.id,
        {
          **CLAIM,
          "description": "Faktura RC-1",
          "expense_date": "2026-10-21",
          "amount": 180,
          "vat_amount": 0,
          "currency": "EUR",
          "exchange_rate": 11.123,
          "expense_account": "4535",
          "claimant_name": "Ägare",
          "lines": [
            {"account_number": "4535", "debit_amount": 180, "credit_amount": 0},
            {"account_number": "2645", "debit_amount": 45, "credit_amount": 0},
            {"account_number": "2614", "debit_amount": 0, "credit_amount": 45},
            {"account_number": "2893", "debit_amount": 0, "credit_amount": 180},
          ],
        },
      )
    )
    assert await entry_lines(session, claim["journal_entry_id"]) == [
      ("4535", Decimal("2002.14"), Decimal(0)),
      ("2645", Decimal("500.54"), Decimal(0)),
      ("2614", Decimal(0), Decimal("500.54")),
      ("2893", Decimal(0), Decimal("2002.14")),
    ]
    stored = await claim_row(session, claim["id"])
    assert stored is not None and (stored["amount_sek"], stored["vat_sek"]) == (Decimal("2002.14"), 0)

  async def test_rejects_unbalanced_custom_lines_before_touching_the_ledger(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, journal: Journal
  ) -> None:
    result = await register_expense_claim(
      session,
      company,
      user.id,
      {
        **CLAIM,
        "description": "x",
        "amount": 100,
        "vat_amount": 0,
        "claimant_name": "Joakim",
        "lines": [{"account_number": "5410", "debit_amount": 90, "credit_amount": 0}, {"account_number": "2893", "debit_amount": 0, "credit_amount": 100}],
      },
    )
    assert isinstance(result, Failure) and result.code == "INVALID_LINES"
    assert journal.inputs == []

  async def test_rejects_custom_lines_that_balance_only_before_each_line_is_rounded(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, journal: Journal
  ) -> None:
    result = await register_expense_claim(
      session,
      company,
      user.id,
      {
        **CLAIM,
        "description": "x",
        "amount": 200.01,
        "vat_amount": 0,
        "claimant_name": "Joakim",
        "lines": [
          {"account_number": "5410", "debit_amount": 100.004, "credit_amount": 0},
          {"account_number": "5420", "debit_amount": 100.004, "credit_amount": 0},
          {"account_number": "2893", "debit_amount": 0, "credit_amount": 200.01},
        ],
      },
    )
    assert isinstance(result, Failure) and (result.code, result.detail) == ("INVALID_LINES", "unbalanced")
    assert journal.inputs == []

  async def test_rejects_custom_lines_whose_liability_credit_does_not_match_the_gross(
    self, session: AsyncSession, company: UUID, user: User, period: UUID
  ) -> None:
    result = await register_expense_claim(
      session,
      company,
      user.id,
      {
        **CLAIM,
        "description": "x",
        "amount": 100,
        "vat_amount": 0,
        "claimant_name": "Joakim",
        "lines": [{"account_number": "5410", "debit_amount": 90, "credit_amount": 0}, {"account_number": "2893", "debit_amount": 0, "credit_amount": 90}],
      },
    )
    assert isinstance(result, Failure) and result.code == "INVALID_LINES"

  async def test_removes_the_claim_row_again_when_the_booking_throws(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, journal: Journal
  ) -> None:
    journal.fail = RuntimeError("period locked")
    with pytest.raises(RuntimeError, match="period locked"):
      await register_expense_claim(session, company, user.id, {**CLAIM, "description": "x", "amount": 100, "vat_amount": 0, "claimant_name": "Joakim"})
    assert await count(session, "expense_claims", company) == 0


# ── createPayoutBatch ──────────────────────────────────────────────────────────────────────────────────────────────


class PayoutRpc:
  """create_expense_payout_batch mocked: `answer` is its row (or an exception to raise); `calls` its arguments."""

  def __init__(self) -> None:
    self.answer: Any = None
    self.calls: list[dict[str, Any]] = []


@pytest.fixture
def payout_rpc(monkeypatch: pytest.MonkeyPatch) -> PayoutRpc:
  rpc = PayoutRpc()

  async def call(session: Any, company_id: Any, claim_ids: Any, payout_date: Any, cash_account: Any, notes: Any, user_id: Any, transaction_id: Any) -> Any:
    rpc.calls.append(
      {
        "p_company_id": company_id,
        "p_claim_ids": claim_ids,
        "p_payout_date": payout_date,
        "p_cash_account": cash_account,
        "p_notes": notes,
        "p_user_id": user_id,
        "p_transaction_id": transaction_id,
      }
    )
    if callable(rpc.answer):
      return await rpc.answer(session)
    return rpc.answer

  monkeypatch.setattr(payout_batch_rpc, "create_expense_payout_batch", call)
  return rpc


COMPANY, USER = "company-1", "user-1"


class TestCreatePayoutBatch:
  async def test_returns_no_claims_without_calling_the_rpc(self, session: AsyncSession, payout_rpc: PayoutRpc) -> None:
    result = await create_payout_batch(session, COMPANY, USER, {"claim_ids": [], "payout_date": "2026-09-05", "cash_account": "1935"})
    assert result == Failure("NO_CLAIMS")
    assert payout_rpc.calls == []

  async def test_books_the_payout_through_the_atomic_rpc_with_deduplicated_claim_ids(
    self, session: AsyncSession, payout_rpc: PayoutRpc, journal: Journal, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    reversals: list[Any] = []
    monkeypatch.setattr(engine, "reverse_entry", lambda *args: reversals.append(args))
    payout_rpc.answer = {"ok": True, "batch_id": "batch-1", "journal_entry_id": "je-2", "voucher_number": 7, "total_sek": "2101.77", "claim_count": 2}
    result = await create_payout_batch(
      session, COMPANY, USER, {"claim_ids": ["c1", "c2", "c1"], "payout_date": "2026-09-05", "cash_account": "1935", "notes": "Septemberutlägg"}
    )
    assert result == {"batch_id": "batch-1", "journal_entry_id": "je-2", "voucher_number": 7, "total_sek": Decimal("2101.77"), "claim_count": 2}
    assert payout_rpc.calls == [
      {
        "p_company_id": COMPANY,
        "p_claim_ids": ["c1", "c2"],
        "p_payout_date": "2026-09-05",
        "p_cash_account": "1935",
        "p_notes": "Septemberutlägg",
        "p_user_id": USER,
        "p_transaction_id": None,
      }
    ]
    # No journal write happens outside the RPC.
    assert journal.inputs == []
    assert reversals == []

  async def test_forwards_the_bank_transaction_so_the_rpc_links_it_in_the_same_transaction(self, session: AsyncSession, payout_rpc: PayoutRpc) -> None:
    payout_rpc.answer = {"ok": True, "batch_id": "batch-2", "journal_entry_id": "je-3", "voucher_number": 8, "total_sek": 1596, "claim_count": 2}
    result = await create_payout_batch(
      session, COMPANY, USER, {"claim_ids": ["c2", "c3"], "payout_date": "2026-09-10", "cash_account": "1930", "transaction_id": "tx-1"}
    )
    assert (ok(result)["batch_id"], result["journal_entry_id"]) == ("batch-2", "je-3")
    assert (payout_rpc.calls[0]["p_transaction_id"], payout_rpc.calls[0]["p_payout_date"]) == ("tx-1", "2026-09-10")

  async def test_echoes_the_bank_line_refusals_amount_mismatch_already_booked_as_typed_codes(self, session: AsyncSession, payout_rpc: PayoutRpc) -> None:
    payout = {"claim_ids": ["c2"], "payout_date": "2026-09-10", "cash_account": "1930", "transaction_id": "tx-1"}
    payout_rpc.answer = {"ok": False, "code": "TX_AMOUNT_MISMATCH", "details": {"transaction_amount": -1500, "claims_total": 1596}}
    mismatch = await create_payout_batch(session, COMPANY, USER, payout)
    assert isinstance(mismatch, Failure) and mismatch.code == "TX_AMOUNT_MISMATCH"
    payout_rpc.answer = {"ok": False, "code": "TX_ALREADY_BOOKED"}
    booked = await create_payout_batch(session, COMPANY, USER, payout)
    assert isinstance(booked, Failure) and booked.code == "TX_ALREADY_BOOKED"

  async def test_echoes_a_refusal_code_from_the_rpc_claims_already_paid_by_a_concurrent_request(self, session: AsyncSession, payout_rpc: PayoutRpc) -> None:
    payout_rpc.answer = {"ok": False, "code": "ALREADY_PAID", "details": {"claim_id": "c1"}}
    result = await create_payout_batch(session, COMPANY, USER, {"claim_ids": ["c1"], "payout_date": "2026-09-05", "cash_account": "1935"})
    assert result == Failure("ALREADY_PAID", '{"claim_id":"c1"}')

  async def test_maps_an_unknown_refusal_code_to_batch_insert_failed(self, session: AsyncSession, payout_rpc: PayoutRpc) -> None:
    payout_rpc.answer = {"ok": False, "code": "SOMETHING_NEW"}
    result = await create_payout_batch(session, COMPANY, USER, {"claim_ids": ["c1"], "payout_date": "2026-09-05", "cash_account": "1935"})
    assert isinstance(result, Failure)
    assert (result.code, result.detail) == ("BATCH_INSERT_FAILED", "SOMETHING_NEW")

  async def test_reports_a_database_error_period_lock_trigger_as_batch_insert_failed_with_the_message(
    self, session: AsyncSession, payout_rpc: PayoutRpc
  ) -> None:
    async def locked(session_: AsyncSession) -> Any:
      async with session_.begin_nested():
        await session_.execute(text("DO $$ BEGIN RAISE EXCEPTION 'Perioden är låst' USING ERRCODE = 'P0001'; END $$"))

    payout_rpc.answer = locked
    result = await create_payout_batch(session, COMPANY, USER, {"claim_ids": ["c1"], "payout_date": "2026-09-05", "cash_account": "1935"})
    # The RPC error rides along so the doors can classify the trigger (PERIOD_LOCKED).
    assert isinstance(result, Failure)
    assert (result.code, result.detail) == ("BATCH_INSERT_FAILED", "Perioden är låst")
    assert isinstance(result.error, DBAPIError)


class TestCreatePayoutBatchClaimOnAPayslip:
  async def test_echoes_on_payslip_as_a_typed_refusal_instead_of_batch_insert_failed(self, session: AsyncSession, payout_rpc: PayoutRpc) -> None:
    payout_rpc.answer = {"ok": False, "code": "ON_PAYSLIP", "details": {"claim_id": "c1", "salary_run_id": "run-1", "period": "2026-06"}}
    result = await create_payout_batch(session, COMPANY, USER, {"claim_ids": ["c1"], "payout_date": "2026-06-30", "cash_account": "1930"})
    assert result == Failure("ON_PAYSLIP", '{"claim_id":"c1","salary_run_id":"run-1","period":"2026-06"}')


# ── deleteExpenseClaim ─────────────────────────────────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def registered(session: AsyncSession, company: UUID, user: User, period: UUID) -> AsyncIterator[dict[str, Any]]:
  """A registered claim with its posted verifikat (the TS's `{ id: 'c1', status: 'registered', journal_entry_id: 'je-1' }`)."""
  yield ok(await register_expense_claim(session, company, user.id, CLAIM))


async def entry_status(session: AsyncSession, entry_id: Any) -> tuple[str, Any]:
  row = (await session.execute(text("SELECT status, reversed_by_id FROM journal_entries WHERE id = CAST(:id AS uuid)"), {"id": str(entry_id)})).one()
  return row[0], row[1]


async def payslip_line(session: AsyncSession, company: UUID, user: User, claim_id: Any, run_status: str = "draft") -> UUID:
  employee = await insert_employee(session, company, user)
  run = await insert_run(session, company, user.id, status=run_status)
  sre = await insert_sre(session, run, employee, company)
  return await insert_line(session, sre, company, amount=Decimal(500), claim_id=UUID(str(claim_id)), account="2893")


class TestDeleteExpenseClaim:
  async def test_refuses_a_claim_scheduled_on_a_payslip_that_has_left_draft_before_any_storno(
    self, session: AsyncSession, company: UUID, user: User, registered: dict[str, Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def on_review_payslip(*_args: Any) -> Any:
      return {"line_id": "li-1", "salary_run_id": "run-1", "run_status": "review", "period_year": 2026, "period_month": 6}

    monkeypatch.setattr(salary_service, "find_payslip_line_for_claim", on_review_payslip)
    result = await delete_expense_claim(session, company, user.id, registered["id"])
    assert isinstance(result, Failure) and result.code == "ON_PAYSLIP"
    assert await entry_status(session, registered["journal_entry_id"]) == ("posted", None)
    assert await claim_row(session, registered["id"]) is not None

  async def test_on_a_draft_payslip_removes_the_line_first_then_the_storno_then_the_claim(
    self, session: AsyncSession, company: UUID, user: User, registered: dict[str, Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    line = await payslip_line(session, company, user, registered["id"])
    run = (
      await session.execute(
        text("""
          UPDATE salary_run_employees e SET calculation_breakdown = '{"steps": []}'::jsonb FROM salary_line_items l
           WHERE l.id = :id AND e.id = l.salary_run_employee_id RETURNING e.salary_run_id::text
        """),
        {"id": line},
      )
    ).scalar_one()
    invalidated: list[tuple[Any, str]] = []
    real = invalidate_calculation.invalidate_run_calculation

    async def invalidate(session_: Any, company_id: Any, *, salary_run_id: str) -> Any:
      assert (await session.execute(text("SELECT count(*) FROM salary_line_items WHERE id = :id"), {"id": line})).scalar_one() == 1
      invalidated.append((company_id, salary_run_id))
      return await real(session_, company_id, salary_run_id=salary_run_id)

    monkeypatch.setattr(invalidate_calculation, "invalidate_run_calculation", invalidate)
    result = ok(await delete_expense_claim(session, company, user.id, registered["id"]))
    assert invalidated == [(str(company), run)]
    breakdown = await session.execute(text("SELECT calculation_breakdown FROM salary_run_employees WHERE salary_run_id = CAST(:r AS uuid)"), {"r": run})
    assert breakdown.scalar_one() is None
    status, reversed_by = await entry_status(session, registered["journal_entry_id"])
    assert result == {"ok": True, "reversal_entry_id": str(reversed_by)}
    assert status == "reversed"
    assert (await session.execute(text("SELECT count(*) FROM salary_line_items WHERE id = :id"), {"id": line})).scalar_one() == 0
    assert await claim_row(session, registered["id"]) is None

  async def test_stops_before_the_storno_when_the_draft_line_cannot_be_removed(
    self, session: AsyncSession, company: UUID, user: User, registered: dict[str, Any]
  ) -> None:
    await payslip_line(session, company, user, registered["id"])
    async with refuse(session, "salary_line_items", "DELETE", "permission denied"):
      result = await delete_expense_claim(session, company, user.id, registered["id"])
    assert result == Failure("DELETE_FAILED", "permission denied")
    assert await entry_status(session, registered["journal_entry_id"]) == ("posted", None)
    assert await claim_row(session, registered["id"]) is not None

  async def test_reverses_the_verifikat_and_removes_the_row(self, session: AsyncSession, company: UUID, user: User, registered: dict[str, Any]) -> None:
    result = ok(await delete_expense_claim(session, company, user.id, registered["id"]))
    status, reversed_by = await entry_status(session, registered["journal_entry_id"])
    assert status == "reversed"
    assert result == {"ok": True, "reversal_entry_id": str(reversed_by)}
    assert await claim_row(session, registered["id"]) is None

  # After a rättelse the claim names the corrected verifikat: that one is in the books, so that one is stornoed. Left on the
  # reversed original, the claim would read as stornoed already and go without a storno, the correction still posted.
  async def test_stornos_the_corrected_verifikat_a_claim_names_after_a_rattelse_never_skipping_the_storno(
    self, session: AsyncSession, company: UUID, user: User, registered: dict[str, Any]
  ) -> None:
    corrected = await storno_service.correct_entry(
      session,
      company,
      user.id,
      registered["journal_entry_id"],
      [{"account_number": "6110", "debit_amount": 500, "credit_amount": 0}, {"account_number": "2893", "debit_amount": 0, "credit_amount": 500}],
    )
    correction = str(corrected["corrected"]["id"])
    await session.execute(
      text("UPDATE expense_claims SET journal_entry_id = CAST(:je AS uuid) WHERE id = CAST(:id AS uuid)"), {"je": correction, "id": registered["id"]}
    )
    result = ok(await delete_expense_claim(session, company, user.id, registered["id"]))
    status, reversed_by = await entry_status(session, correction)
    assert status == "reversed"
    assert result == {"ok": True, "reversal_entry_id": str(reversed_by)}
    assert await claim_row(session, registered["id"]) is None

  async def test_refuses_a_paid_claim(self, session: AsyncSession, company: UUID, user: User) -> None:
    claim = await insert_claim(session, company, user, status="paid")
    assert await delete_expense_claim(session, company, user.id, str(claim)) == Failure("ALREADY_PAID")
    assert await claim_row(session, claim) is not None

  async def test_reuses_an_existing_storno_when_a_previous_delete_already_reversed_the_entry(
    self, session: AsyncSession, company: UUID, user: User, registered: dict[str, Any]
  ) -> None:
    # Retry after a delete that failed with the storno already posted: the entry is 'reversed', so reverseEntry would
    # refuse it.
    storno = await engine.reverse_entry(session, company, user.id, registered["journal_entry_id"], expense_claim_removal=True)
    result = ok(await delete_expense_claim(session, company, user.id, registered["id"]))
    assert result == {"ok": True, "reversal_entry_id": str(storno["id"])}
    assert (await session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": company})).scalar_one() == 2

  async def test_answers_not_found_for_an_unknown_claim(self, session: AsyncSession, company: UUID, user: User) -> None:
    assert await delete_expense_claim(session, company, user.id, str(uuid4())) == Failure("NOT_FOUND")

  async def test_reports_a_failed_payslip_lookup_instead_of_throwing(
    self, session: AsyncSession, company: UUID, user: User, registered: dict[str, Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def down(*_args: Any) -> Any:
      raise RuntimeError("db down")

    monkeypatch.setattr(salary_service, "find_payslip_line_for_claim", down)
    assert await delete_expense_claim(session, company, user.id, registered["id"]) == Failure("DELETE_FAILED", "db down")
    assert await entry_status(session, registered["journal_entry_id"]) == ("posted", None)

  # journal_entry_id is NULL for two unrelated reasons; the recoverable one must not dead-end the row.
  async def test_stornos_the_entry_that_journal_entries_still_points_at_when_the_back_link_is_missing(
    self, session: AsyncSession, company: UUID, user: User, registered: dict[str, Any]
  ) -> None:
    await session.execute(text("UPDATE expense_claims SET journal_entry_id = NULL WHERE id = CAST(:id AS uuid)"), {"id": registered["id"]})
    result = ok(await delete_expense_claim(session, company, user.id, registered["id"]))
    status, reversed_by = await entry_status(session, registered["journal_entry_id"])
    assert status == "reversed"
    assert result == {"ok": True, "reversal_entry_id": str(reversed_by)}
    assert await claim_row(session, registered["id"]) is None

  async def test_hard_deletes_the_row_when_the_verifikat_is_gone_with_nothing_left_to_storno(self, session: AsyncSession, company: UUID, user: User) -> None:
    claim = await insert_claim(session, company, user)
    assert ok(await delete_expense_claim(session, company, user.id, str(claim))) == {"ok": True, "reversal_entry_id": None}
    assert await count(session, "journal_entries", company) == 0
    assert await claim_row(session, claim) is None


# ── registerExpenseClaim: custom lines from a supplier invoice ─────────────────────────────────────────────────────


class TestRegisterExpenseClaimCustomLinesFromASupplierInvoice:
  async def test_carries_each_line_dimension_bag_onto_the_posted_verifikat_dimensions_pr7(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, journal: Journal
  ) -> None:
    ok(
      await register_expense_claim(
        session,
        company,
        user.id,
        {
          **CLAIM,
          "description": "Faktura LF-001, Pressbyrån (ankomstnr 1)",
          "expense_account": "6110",
          "claimant_name": "Ägare",
          "lines": [
            {"account_number": "6110", "debit_amount": 400, "credit_amount": 0, "dimensions": {"1": "KS01", "6": "P001"}},
            {"account_number": "2641", "debit_amount": 100, "credit_amount": 0, "dimensions": {"1": "KS01"}},
            {"account_number": "2893", "debit_amount": 0, "credit_amount": 500, "dimensions": {"1": "KS01"}},
          ],
        },
      )
    )
    by_account = {line["account_number"]: line for line in journal.inputs[0]["lines"]}
    assert by_account["6110"]["dimensions"] == {"1": "KS01", "6": "P001"}
    assert by_account["2641"]["dimensions"] == {"1": "KS01"}
    assert by_account["2893"]["dimensions"] == {"1": "KS01"}
    assert by_account["2893"]["credit_amount"] == 500

  async def test_a_line_without_a_bag_posts_without_a_dimensions_key(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, journal: Journal
  ) -> None:
    ok(
      await register_expense_claim(
        session,
        company,
        user.id,
        {
          **CLAIM,
          "description": "Kvitto",
          "amount": 100,
          "vat_amount": 0,
          "claimant_name": "Ägare",
          "lines": [{"account_number": "5410", "debit_amount": 100, "credit_amount": 0}, {"account_number": "2893", "debit_amount": 0, "credit_amount": 100}],
        },
      )
    )
    for line in journal.inputs[0]["lines"]:
      assert "dimensions" not in line


# ── registerExpenseClaim: omvänd skattskyldighet on a receipt from abroad (crm#1028) ───────────────────────────────

SAAS = {
  "description": "SaaS-abonnemang",
  "expense_date": "2026-09-01",
  "amount": 25,
  "vat_amount": 0,
  "currency": "USD",
  "exchange_rate": 10.5,
  "expense_account": "6540",
  "claimant_name": "Ägare",
}


class TestRegisterExpenseClaimReverseChargeOnAReceiptFromAbroad:
  async def test_books_the_fiktiv_moms_and_the_ruta_22_basis_pair_on_the_sek_amount_balanced(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, journal: Journal
  ) -> None:
    claim = ok(await register_expense_claim(session, company, user.id, {**SAAS, "reverse_charge": "non_eu_services"}))
    lines = await entry_lines(session, claim["journal_entry_id"])
    assert lines == [
      ("6540", Decimal("262.50"), Decimal(0)),
      ("2645", Decimal("65.63"), Decimal(0)),
      ("2614", Decimal(0), Decimal("65.63")),
      ("4531", Decimal("262.50"), Decimal(0)),
      ("4598", Decimal(0), Decimal("262.50")),
      ("2893", Decimal(0), Decimal("262.50")),
    ]
    cost = journal.inputs[0]["lines"][0]
    assert (cost["currency"], cost["amount_in_currency"], cost["exchange_rate"]) == ("USD", 25, 10.5)
    assert sum(debit for _, debit, _ in lines) == sum(credit for _, _, credit in lines)
    # Nothing is deductible on 2641: the claim owes the gross and shows no VAT.
    assert (Decimal(str(claim["amount_sek"])), claim["vat_sek"]) == (Decimal("262.5"), 0)

  async def test_adds_no_basis_pair_when_the_cost_account_reports_the_ruta_itself(self, session: AsyncSession, company: UUID, user: User, period: UUID) -> None:
    claim = ok(
      await register_expense_claim(
        session,
        company,
        user.id,
        {**SAAS, "currency": "EUR", "exchange_rate": 11, "amount": 10, "expense_account": "4535", "reverse_charge": "eu_services"},
      )
    )
    assert [account for account, _, _ in await entry_lines(session, claim["journal_entry_id"])] == ["4535", "2645", "2614", "2893"]

  @pytest.mark.parametrize(
    ("account", "treatment", "rate"),
    [
      pytest.param("4545", None, None, id="the import basis (ruta 50)"),
      pytest.param("6541", "reverse_charge_eu_services", 0, id="a reverse-charge momskod without a rate"),
      pytest.param("4535", None, None, id="the other region (4535 is ruta 21)"),
    ],
  )
  async def test_refuses_reverse_charge_on_an_account_that_cannot_carry_it_before_writing_anything(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, journal: Journal, account: str, treatment: str | None, rate: float | None
  ) -> None:
    await store_vat_row(session, company, account, treatment, rate)
    result = await register_expense_claim(session, company, user.id, {**SAAS, "expense_account": account, "reverse_charge": "non_eu_services"})
    assert isinstance(result, Failure) and result.code == "INVALID_LINES"
    assert await count(session, "expense_claims", company) == 0
    assert journal.inputs == []

  async def test_books_a_receipt_from_abroad_without_reverse_charge_gross_with_no_moms_lines(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    with recorded(session, monkeypatch) as statements:
      claim = ok(await register_expense_claim(session, company, user.id, SAAS))
    assert [account for account, _, _ in await entry_lines(session, claim["journal_entry_id"])] == ["6540", "2893"]
    assert [s for s in statements if "default_vat_treatment" in s] == []

  @pytest.mark.parametrize(
    "extra",
    [
      pytest.param({"vat_amount": 5}, id="with VAT on the receipt"),
      pytest.param(
        {
          "lines": [
            {"account_number": "6540", "debit_amount": 25, "credit_amount": 0},
            {"account_number": "2893", "debit_amount": 0, "credit_amount": 25},
          ]
        },
        id="beside custom lines",
      ),
    ],
  )
  async def test_refuses_reverse_charge_before_touching_the_database(
    self, session: AsyncSession, company: UUID, user: User, journal: Journal, monkeypatch: pytest.MonkeyPatch, extra: dict[str, Any]
  ) -> None:
    with recorded(session, monkeypatch) as statements:
      result = await register_expense_claim(session, company, user.id, {**SAAS, **extra, "reverse_charge": "eu_services"})
    assert isinstance(result, Failure) and result.code == "INVALID_LINES"
    assert statements == []
    assert journal.inputs == []
