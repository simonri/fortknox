"""Port of src/lib/invoices/autogiro/__tests__/service.test.ts (15) over the real tables: a Supabase answer the TS queued is
a row here."""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.journal_rpc import RpcError
from api.invoices import autogiro_service as service
from api.models.user import User
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, scalar
from api.tests.invoicing.conftest import insert_customer, insert_invoice, invoice_row
from api.tests.invoicing.invoice_file_rows import insert_delivery
from api.tests.invoicing.test_autogiro_files import CUSTOMER_NUMBER, PAYEE_BG_DIGITS
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TODAY = "2026-11-20"


class Autogiro:
  """A company with the agreement, one customer (Anna) and her active mandate 5501."""

  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user
    self.customer = uuid4()

  async def seed(self, *, settings: bool = True, mandate: bool = True) -> None:
    await insert_customer(self.session, self.company, self.user.id, "Anna Andersson", id=self.customer)
    if settings:
      await service.save_autogiro_settings(self.session, self.company, {"customer_number": CUSTOMER_NUMBER, "bankgiro": PAYEE_BG_DIGITS})
    if mandate:
      assert (await service.add_existing_mandate(self.session, self.company, {"customer_id": str(self.customer), "payer_number": "5501"}))["ok"]

  async def invoice(self, number: str = "1001", payer: str | None = "5501", **columns: Any) -> UUID:
    """An issued invoice that announced Autogiro. OCR of 1001 is 10017. The payer number is set past the trigger that copies
    it from the mandate while the invoice is a draft."""
    values: dict[str, Any] = {"total": Decimal(1000), "remaining_amount": Decimal(1000), "status": "sent", **columns}
    invoice = await insert_invoice(
      self.session,
      self.company,
      self.user.id,
      customer_id=self.customer,
      invoice_number=number,
      **{"invoice_date": date(2026, 11, 2), "due_date": date(2026, 11, 30), **values},
    )
    await self.session.execute(text("SET LOCAL session_replication_role = replica"))
    await self.session.execute(text("UPDATE invoices SET autogiro_payer_number = :p WHERE id = :id"), {"p": payer, "id": invoice})
    await self.session.execute(text("SET LOCAL session_replication_role = origin"))
    return invoice

  async def deliver(self, invoice: UUID, sent_at: datetime) -> None:
    await insert_delivery(self.session, self.company, self.user.id, invoice, status="marked_sent", sent_at=sent_at)

  async def due(self) -> list[dict[str, Any]]:
    return await service.load_due_autogiro_invoices(self.session, self.company, TODAY)

  async def write(self, **input_: Any) -> dict[str, Any]:
    return await service.create_debit_file(self.session, self.company, self.user.id, {"today": TODAY, **input_})

  async def debits(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(text("SELECT * FROM autogiro_debits WHERE company_id = :c ORDER BY created_at, id"), {"c": self.company})
    return [dict(r) for r in rows.mappings()]

  async def files(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(text("SELECT * FROM autogiro_files WHERE company_id = :c"), {"c": self.company})
    return [dict(r) for r in rows.mappings()]

  async def mandate_id(self, payer: str = "5501") -> str:
    return str(await scalar(self.session, "SELECT id FROM autogiro_mandates WHERE company_id = :c AND payer_number = :p", c=self.company, p=payer))


@pytest.fixture
def ag(session: AsyncSession, company: UUID, user: User) -> Autogiro:
  return Autogiro(session, company, user)


class TestSaveAutogiroSettings:
  async def test_stores_the_kundnummer_and_the_bankgiro_digits_only(self, ag: Autogiro) -> None:
    expected = {"ok": True, "settings": {"customer_number": "12345", "bankgiro": PAYEE_BG_DIGITS}}
    assert await service.save_autogiro_settings(ag.session, ag.company, {"customer_number": "012 345", "bankgiro": "991-2346"}) == expected
    # Added in the port: saved again, it is the same row.
    assert await service.save_autogiro_settings(ag.session, ag.company, {"customer_number": "12345", "bankgiro": PAYEE_BG_DIGITS}) == expected
    assert await service.load_autogiro_settings(ag.session, ag.company) == expected["settings"]

  @pytest.mark.parametrize(
    ("customer_number", "bankgiro", "field"), [("1", "9912347", "bankgiro"), ("1234567", PAYEE_BG_DIGITS, "customer_number"), ("1", "x", "bankgiro")]
  )
  async def test_refuses_a_wrong_check_digit_and_a_kundnummer_longer_than_6_digits(self, ag: Autogiro, customer_number: str, bankgiro: str, field: str) -> None:
    result = await service.save_autogiro_settings(ag.session, ag.company, {"customer_number": customer_number, "bankgiro": bankgiro})
    assert result == {"ok": False, "code": "AUTOGIRO_SETTINGS_INVALID", "details": {"field": field}}
    assert await service.load_autogiro_settings(ag.session, ag.company) is None


class TestLoadDueAutogiroInvoices:
  async def test_debits_the_customers_share_of_a_rut_invoice_on_the_due_date(self, ag: Autogiro) -> None:
    await ag.seed()
    invoice = await ag.invoice(deduction_total=Decimal(500), remaining_amount=Decimal(500))
    await ag.deliver(invoice, datetime(2026, 11, 3, 8, tzinfo=UTC))
    # Added in the port: the day is the UTC one, as the TS sliced the stored timestamp.
    await ag.deliver(invoice, datetime(2026, 11, 2, 23, 30, tzinfo=UTC))
    assert await ag.due() == [
      {
        "invoice_id": str(invoice),
        "invoice_number": "1001",
        "customer_id": str(ag.customer),
        "customer_name": "Anna Andersson",
        "payer_number": "5501",
        "mandate_id": await ag.mandate_id(),
        "due_date": "2026-11-30",
        "notice_date": "2026-11-02",
        "debit_date": "2026-11-30",
        "amount": 500,
        "reference": "10017",
        "blocker": None,
      }
    ]

  async def test_says_why_an_invoice_cannot_go_in(self, ag: Autogiro) -> None:
    await ag.seed()
    await ag.invoice("1", payer="9999")
    await ag.invoice("2", status="partially_paid", paid_amount=Decimal(1000), remaining_amount=Decimal(0))
    await ag.invoice("12345678901234567")
    assert {d["invoice_number"]: d["blocker"] for d in await ag.due()} == {
      "1": "mandate_not_active",
      "2": "nothing_to_pay",
      "12345678901234567": "reference_unusable",
    }

  async def test_leaves_out_an_invoice_already_in_a_live_debit(self, ag: Autogiro) -> None:
    await ag.seed()
    await ag.invoice()
    assert (await ag.write())["ok"]
    assert await ag.due() == []

  async def test_reads_only_issued_invoices_that_announced_autogiro(self, ag: Autogiro) -> None:
    await ag.seed()
    await ag.invoice("1", payer=None)
    await ag.invoice("2", status="paid", remaining_amount=Decimal(0))
    await ag.invoice("3", status="draft")
    for number, status in (("4", "sent"), ("5", "overdue"), ("6", "partially_paid")):
      await ag.invoice(number, status=status)
    assert {d["invoice_number"] for d in await ag.due()} == {"4", "5", "6"}


class TestCreateDebitFile:
  async def test_writes_one_tk82_per_invoice_on_its_payment_day_records_the_debits_and_stores_the_file(self, ag: Autogiro) -> None:
    await ag.seed()
    invoice = await ag.invoice()
    blocked = await ag.invoice("1002", payer="9999")
    result = await ag.write()
    assert (result["ok"], result["debits"], result["total"]) == (True, 1, 1000)
    assert result["file"]["filename"] == "autogiro-betalningar-2026-11-20.txt"
    assert [d["invoice_id"] for d in result["skipped"]] == [str(blocked)]

    [debit] = await ag.debits()
    assert {k: debit[k] for k in ("invoice_id", "payer_number", "amount", "debit_date", "reference", "status")} == {
      "invoice_id": invoice,
      "payer_number": "5501",
      "amount": 1000,
      "debit_date": date(2026, 11, 30),
      "reference": "10017",
      "status": "sent",
    }
    assert (str(debit["mandate_id"]), str(debit["file_id"])) == (await ag.mandate_id(), result["file"]["id"])

    [stored] = await ag.files()
    assert (stored["kind"], stored["direction"], stored["created_by"]) == ("debits", "to_bankgirot", ag.user.id)
    assert stored["summary"] == {"debits": 1, "total": 1000, "first_date": "2026-11-30", "last_date": "2026-11-30"}
    opening, line, end = stored["content"].split("\r\n")
    assert opening.startswith("0120261120AUTOGIRO")
    amount, payer, bankgiro = "100000".zfill(12), "5501".zfill(16), PAYEE_BG_DIGITS.zfill(10)
    assert line == f"82202611300{' ' * 4}{payer}{amount}{bankgiro}{'10017'.ljust(16)}{' ' * 11}"
    assert end == ""

  async def test_refuses_when_no_invoice_can_go_in_and_without_the_agreement(self, ag: Autogiro) -> None:
    await ag.seed(settings=False)
    assert (await ag.write())["code"] == "AUTOGIRO_SETTINGS_MISSING"
    await service.save_autogiro_settings(ag.session, ag.company, {"customer_number": CUSTOMER_NUMBER, "bankgiro": PAYEE_BG_DIGITS})
    invoice = await ag.invoice(payer="9999")
    assert await ag.write() == {"ok": False, "code": "AUTOGIRO_NOTHING_TO_DEBIT", "details": {"skipped": 1}}
    # Added in the port: only the chosen invoices are read.
    assert (await ag.write(invoice_ids=[str(uuid4())]))["details"] == {"skipped": 0}
    assert (await ag.write(invoice_ids=[str(invoice)]))["details"] == {"skipped": 1}
    assert await ag.files() == []

  async def test_refuses_an_invoice_another_request_just_put_in_a_file(self, ag: Autogiro, monkeypatch: pytest.MonkeyPatch) -> None:
    await ag.seed()
    await ag.invoice()
    due = await ag.due()
    assert (await ag.write())["ok"]

    async def read_before(*_args: Any) -> list[dict[str, Any]]:
      return due

    monkeypatch.setattr(service, "load_due_autogiro_invoices", read_before)
    assert await ag.write() == {"ok": False, "code": "AUTOGIRO_DEBIT_ALREADY_LIVE"}
    assert len(await ag.files()) == 1


class TestWithdrawDebitFile:
  async def test_cancels_the_debits_bankgirot_has_not_reported_on(self, ag: Autogiro) -> None:
    await ag.seed()
    await ag.invoice("1")
    await ag.invoice("2")
    file = (await ag.write())["file"]["id"]
    first = (await ag.debits())[0]["id"]
    await ag.session.execute(text("UPDATE autogiro_debits SET status = 'cancelled' WHERE id = :id"), {"id": first})
    assert await service.withdraw_debit_file(ag.session, ag.company, file) == {"ok": True, "cancelled": 1}
    debits = {d["id"]: d for d in await ag.debits()}
    assert {d["status"] for d in debits.values()} == {"cancelled"}
    assert [d["status_text"] for id_, d in debits.items() if id_ != first] == [service.AUTOGIRO_STATUS_TEXT["withdrawn"]]
    # Added in the port: the invoices can go into a new file.
    assert len(await ag.due()) == 2

  async def test_refuses_a_file_already_reported_on_and_one_that_is_not_a_debit_file(self, ag: Autogiro) -> None:
    await ag.seed()
    await ag.invoice()
    file = (await ag.write())["file"]["id"]
    await ag.session.execute(text("UPDATE autogiro_debits SET status = 'debited'"))
    assert await service.withdraw_debit_file(ag.session, ag.company, file) == {"ok": False, "code": "AUTOGIRO_FILE_ALREADY_REPORTED"}
    await ag.session.execute(text("UPDATE autogiro_files SET kind = 'payment_specification', direction = 'from_bankgirot'"))
    assert await service.withdraw_debit_file(ag.session, ag.company, file) == {"ok": False, "code": "AUTOGIRO_FILE_NOT_FOUND"}


class TestMandates:
  async def add(self, ag: Autogiro, customer: UUID, payer: str) -> dict[str, Any]:
    return await service.add_existing_mandate(ag.session, ag.company, {"customer_id": str(customer), "payer_number": payer})

  async def test_registers_an_existing_mandate_on_a_customer_by_its_payer_number(self, ag: Autogiro) -> None:
    await ag.seed(mandate=False)
    result = await self.add(ag, ag.customer, "0005501")
    assert result["ok"] is True
    [mandate] = await service.load_mandates(ag.session, ag.company)
    assert result["mandate"] == mandate
    assert (mandate["payer_number"], mandate["source"], mandate["customer_id"], mandate["status"]) == ("5501", "manual", str(ag.customer), "active")

  async def test_refuses_a_bad_payer_number_another_companys_customer_and_a_customer_who_already_has_one(
    self, ag: Autogiro, session: AsyncSession, user: User
  ) -> None:
    await ag.seed()
    other_company = await make_company(session, user, name="Other AB", active=False)
    foreign = await insert_customer(session, other_company, user.id, "Annan")
    second = await insert_customer(session, ag.company, user.id, "Bo")
    assert await self.add(ag, second, "abc") == {"ok": False, "code": "AUTOGIRO_PAYER_NUMBER_INVALID"}
    assert await self.add(ag, foreign, "1") == {"ok": False, "code": "AUTOGIRO_CUSTOMER_NOT_FOUND"}
    assert await self.add(ag, ag.customer, "1") == {"ok": False, "code": "AUTOGIRO_CUSTOMER_HAS_MANDATE"}
    # Added in the port: an active payer number another customer holds, and one that is free again.
    assert await self.add(ag, second, "5501") == {"ok": False, "code": "AUTOGIRO_PAYER_NUMBER_TAKEN"}
    await service.cancel_mandate(session, ag.company, user.id, await ag.mandate_id(), TODAY)
    revived = await self.add(ag, second, "5501")
    assert (revived["mandate"]["customer_id"], revived["mandate"]["status"], revived["mandate"]["status_changed_on"]) == (str(second), "active", None)

  async def test_links_a_payer_to_a_customer_unless_that_customer_already_has_another_active_mandate(self, ag: Autogiro) -> None:
    await ag.seed()
    second = await insert_customer(ag.session, ag.company, ag.user.id, "Bo")
    first_mandate = await ag.mandate_id()

    async def link(mandate: str, customer: UUID | None) -> dict[str, Any]:
      return await service.link_mandate(ag.session, ag.company, mandate, str(customer) if customer else None)

    assert (await link(first_mandate, second))["mandate"]["customer_id"] == str(second)
    assert (await self.add(ag, ag.customer, "7"))["ok"]
    assert await link(first_mandate, ag.customer) == {"ok": False, "code": "AUTOGIRO_CUSTOMER_HAS_MANDATE"}
    assert await link(first_mandate, uuid4()) == {"ok": False, "code": "AUTOGIRO_CUSTOMER_NOT_FOUND"}
    assert await link(str(uuid4()), None) == {"ok": False, "code": "AUTOGIRO_MANDATE_NOT_FOUND"}
    assert (await link(first_mandate, None))["mandate"]["customer_id"] is None

  async def test_cancels_a_mandate_the_tk03_file_is_stored_and_debiting_stops(self, ag: Autogiro) -> None:
    await ag.seed()
    draft = await insert_invoice(ag.session, ag.company, ag.user.id, customer_id=ag.customer)
    assert (await invoice_row(ag.session, draft))["autogiro_payer_number"] == "5501"
    mandate = await ag.mandate_id()
    result = await service.cancel_mandate(ag.session, ag.company, ag.user.id, mandate, TODAY)
    assert result["file"]["filename"] == "autogiro-makulering-5501-2026-11-20.txt"
    assert (result["mandate"]["status"], result["mandate"]["status_changed_on"]) == ("cancelled", TODAY)
    [stored] = await ag.files()
    assert stored["kind"] == "mandates"
    assert stored["content"].split("\r\n")[1] == f"03{PAYEE_BG_DIGITS.zfill(10)}{'5501'.zfill(16)}{' ' * 52}"
    # Added in the port: the customer's draft drops Autogiro with it, and it cannot be cancelled twice.
    assert (await invoice_row(ag.session, draft))["autogiro_payer_number"] is None
    assert (await service.cancel_mandate(ag.session, ag.company, ag.user.id, mandate, TODAY))["code"] == "AUTOGIRO_MANDATE_NOT_ACTIVE"


class TestOverview:
  """Added in the port: loadAutogiroOverview and loadStoredFile have no TS test."""

  async def test_shows_the_agreement_mandates_debits_and_files(self, ag: Autogiro) -> None:
    await ag.seed()
    await ag.invoice()
    file = (await ag.write())["file"]
    overview = await service.load_autogiro_overview(ag.session, ag.company, TODAY)
    assert overview["settings"] == {"customer_number": CUSTOMER_NUMBER, "bankgiro": PAYEE_BG_DIGITS}
    assert [m["customer_name"] for m in overview["mandates"]] == ["Anna Andersson"]
    assert overview["due"] == []
    assert [(d["invoice_number"], d["customer_name"], d["amount"], d["file_id"]) for d in overview["debits"]] == [("1001", "Anna Andersson", 1000, file["id"])]
    assert [(f["id"], f["stored"], f["summary"]["debits"]) for f in overview["files"]] == [(file["id"], True, 1)]
    assert "content" not in overview["files"][0]

  async def test_reads_a_stored_file_and_says_when_it_was_not_stored(self, ag: Autogiro) -> None:
    await ag.seed()
    await ag.invoice()
    file = (await ag.write())["file"]
    stored = await service.load_stored_file(ag.session, ag.company, file["id"])
    assert (stored["filename"], stored["content"].count("\r\n")) == (file["filename"], 2)
    await ag.session.execute(text("UPDATE autogiro_files SET content = NULL"))
    assert await service.load_stored_file(ag.session, ag.company, file["id"]) == {"ok": False, "code": "AUTOGIRO_FILE_NOT_STORED"}
    assert await service.load_stored_file(ag.session, ag.company, str(uuid4())) == {"ok": False, "code": "AUTOGIRO_FILE_NOT_FOUND"}


class TestWritePolicies:
  """Added in the port: the INSERT and UPDATE policies of autogiro_mandates, autogiro_files and autogiro_debits, which the
  writers carry (PLAN 4.1 step 4; the settings' are tests/integrity/test_pg_autogiro.py)."""

  async def writes(self, ag: Autogiro, mandate: str, file: str) -> list[Any]:
    session, company, user, customer = ag.session, ag.company, ag.user.id, str(ag.customer)
    return [
      lambda: service.add_existing_mandate(session, company, {"customer_id": customer, "payer_number": "9"}),
      lambda: service.link_mandate(session, company, mandate, None),
      lambda: service.cancel_mandate(session, company, user, mandate, TODAY),
      lambda: service.create_debit_file(session, company, user, {"today": TODAY}),
      lambda: service.withdraw_debit_file(session, company, file),
    ]

  @pytest.mark.parametrize("caller", ["a viewer", "a member of another company", "a member whose active company is another"])
  async def test_refuse_a_caller_who_may_not_write_the_active_company(self, ag: Autogiro, session: AsyncSession, user: User, caller: str) -> None:
    await ag.seed()
    await ag.invoice()
    file = (await ag.write())["file"]["id"]
    await ag.invoice("1002")
    other = await make_company(session, user, name="Other AB", active=False)
    who = await insert_user(session)
    if caller != "a member of another company":
      await insert_company_member(session, ag.company, who, "viewer" if caller == "a viewer" else "admin")
    await insert_company_member(session, other, who, "admin")
    writes = await self.writes(ag, await ag.mandate_id(), file)
    async with as_user(session, who, ag.company if caller == "a viewer" else other):
      for write in writes:
        with pytest.raises(RpcError, match="unauthorized"):
          await write()
    assert len(await ag.files()) == 1
    assert [m["status"] for m in await service.load_mandates(session, ag.company)] == ["active"]
