"""Port of src/lib/invoices/autogiro/__tests__/import-report.test.ts (14) over the real tables: a Supabase answer the TS
queued is a row here."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.journal_rpc import RpcError
from api.invoices import autogiro_report as report
from api.invoices import autogiro_service as service
from api.models.user import User
from api.payment_files.service import format_bankgiro_number
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user
from api.tests.invoicing.autogiro_report_records import record, report_file, report_opening, zero
from api.tests.invoicing.conftest import insert_customer, insert_invoice
from api.tests.invoicing.test_autogiro_files import CUSTOMER_NUMBER, PAYEE_BG_DIGITS, PAYER_BG_DIGITS
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BG10 = zero(PAYEE_BG_DIGITS, 10)
PAYEE_BG = format_bankgiro_number(PAYEE_BG_DIGITS)
AGREEMENT = {"customer_number": CUSTOMER_NUMBER, "bankgiro": PAYEE_BG_DIGITS}


def payment(day: str, payer: str, ore: int, reference: str, status: str) -> str:
  return record("82", (3, day), (11, "0"), (16, zero(payer, 16)), (32, zero(ore, 12)), (44, BG10), (54, reference), (80, status))


def deposit(day: str, serial: str, ore: int, count: int) -> str:
  return record("15", (3, zero("30001234567", 35)), (38, day), (46, serial), (51, zero(ore, 18)), (72, zero(count, 8)))


def refund(day: str, payer: str, ore: int, reference: str, reason: str) -> list[str]:
  withdrawal = record("17", (3, zero("30001234567", 35)), (38, day), (46, "00001"), (51, zero(ore, 18)), (72, zero(1, 8)))
  return [withdrawal, record("77", (3, "20261130"), (16, zero(payer, 16)), (32, zero(ore, 12)), (44, BG10), (54, reference), (70, day), (78, reason))]


def spec_end(tk15: int, tk82: int, tk17: int = 0, tk77: int = 0) -> str:
  counts = ((15, zero(tk15, 6)), (21, zero(tk82, 12)), (33, zero(0, 6)), (39, zero(0, 12)), (51, zero(tk17, 6)), (57, zero(tk77, 12)))
  return record("09", (3, "20261130"), (11, "9900"), *counts)


def specification(*records: str) -> str:
  return report_file(report_opening("BET. SPEC & STOPP TK", "20261130"), *records)


# Two debits completed (1 000,00 and 500,00), one stopped for lack of cover (300,00).
SPECIFICATION = specification(
  deposit("20261130", "00021", 150000, 2),
  payment("20261130", "5501", 100000, "10017", "0"),
  payment("20261130", "5502", 50000, "10025", "0"),
  payment("20261130", "5503", 30000, "10033", "1"),
  spec_end(1, 2),
)


def internet_bank(*records: str) -> str:
  opening = record("51", (3, "20261102"), (11, "9900"), (15, BG10), (25, "AG-EMEDGIV"))
  mandates = sum(r.startswith("52") for r in records)
  return report_file(opening, *records, record("59", (3, "20261102"), (11, "9900"), (15, zero(mandates, 7))))


def tk52(payer: str, account: str, identity: str) -> str:
  return record("52", (3, BG10), (13, payer.rjust(16, "0")), (29, account), (45, identity), (62, "0"))


INTERNET_BANK = internet_bank(
  tk52("7001", "3000000001234567", "198001011234"),
  record("54", (3, "Eva Ek")),
  tk52("7002", "3000000007654321", "198502022345"),
  record("54", (3, "Olle Ost")),
)


def notice(*records: str) -> str:
  end = record("09", (3, "20261103"), (11, "9900"), (15, zero(len(records), 7)))
  return report_file(report_opening("AG-MEDAVI", "20261103"), *records, end)


def tk73(payer: str, information: str, comment: str) -> str:
  return record("73", (3, BG10), (13, zero(payer, 16)), (29, "3000000001234567"), (45, "198001011234"), (62, information), (64, comment), (66, "20261103"))


class Reports:
  """A company with the agreement, reading reports on 2026-11-30."""

  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user

  async def agreement(self, bankgiro: str = PAYEE_BG_DIGITS) -> None:
    assert (await service.save_autogiro_settings(self.session, self.company, {**AGREEMENT, "bankgiro": bankgiro}))["ok"]

  async def customer(self, name: str, **columns: Any) -> str:
    return str(await insert_customer(self.session, self.company, self.user.id, name, **columns))

  async def debit(self, payer: str, reference: str, number: str, *, status: str = "sent", amount: str = "1000", day: str = "2026-11-30") -> str:
    customer = await insert_customer(self.session, self.company, self.user.id, f"Kund {number}")
    invoice = await insert_invoice(self.session, self.company, self.user.id, customer_id=customer, invoice_number=number, status="sent")
    row = await self.session.execute(
      text("""
        INSERT INTO autogiro_debits (company_id, invoice_id, payer_number, reference, status, amount, debit_date)
        VALUES (:c, :i, :p, :r, :s, :a, :d) RETURNING id
      """),
      {"c": self.company, "i": invoice, "p": payer, "r": reference, "s": status, "a": Decimal(amount), "d": date.fromisoformat(day)},
    )
    return str(row.scalar_one())

  async def three_debits(self) -> None:
    for payer, reference, number in (("5501", "10017", "1001"), ("5502", "10025", "1002"), ("5503", "10033", "1003")):
      await self.debit(payer, reference, number)

  async def mandate(self, payer: str, customer: str | None = None, status: str = "active", payer_name: str | None = None) -> None:
    await self.session.execute(
      text("""
        INSERT INTO autogiro_mandates (company_id, customer_id, payer_number, status, source, payer_name)
        VALUES (:c, CAST(:cu AS uuid), :p, :s, 'manual', :n)
      """),
      {"c": self.company, "cu": customer, "p": payer, "s": status, "n": payer_name},
    )

  async def read(self, content: str, **over: Any) -> dict[str, Any]:
    values = {"filename": "report.txt", "apply": True, "today": "2026-11-30", **over}
    return await report.import_autogiro_report(self.session, company_id=self.company, user_id=self.user.id, content=content, **values)

  async def rows(self, table: str, columns: str, order: str) -> list[tuple[Any, ...]]:
    result = await self.session.execute(text(f"SELECT {columns} FROM {table} WHERE company_id = :c ORDER BY {order}"), {"c": self.company})
    return [tuple(r) for r in result.all()]

  async def debits(self) -> list[tuple[Any, ...]]:
    return await self.rows("autogiro_debits", "payer_number, status, status_text, status_date", "payer_number")

  async def mandates(self) -> list[tuple[Any, ...]]:
    return await self.rows("autogiro_mandates", "payer_number, status, CAST(customer_id AS text), source, payer_name", "payer_number")

  async def files(self) -> list[tuple[Any, ...]]:
    return await self.rows("autogiro_files", "direction, kind, content, summary", "created_at")


@pytest.fixture
def ag(session: AsyncSession, company: UUID, user: User) -> Reports:
  return Reports(session, company, user)


UNTOUCHED = [("5501", "sent", None, None), ("5502", "sent", None, None), ("5503", "sent", None, None)]


class TestBetalningsspecifikation:
  async def test_marks_each_debit_and_hands_back_the_deposit_to_settle_shaped_like_a_bg_max_deposit(self, ag: Reports) -> None:
    await ag.agreement()
    await ag.three_debits()
    result = await ag.read(SPECIFICATION)
    assert (result["ok"], result["kind"], result["applied"], result["repeat"]) == (True, "payment_specification", True, False)
    assert result["file_id"] == str((await ag.rows("autogiro_files", "id", "id"))[0][0])
    assert [(d["invoice_number"], d["outcome"]) for d in result["debits"]] == [("1001", "debited"), ("1002", "debited"), ("1003", "failed")]
    day = date(2026, 11, 30)
    assert await ag.debits() == [
      ("5501", "debited", None, day),
      ("5502", "debited", None, day),
      ("5503", "failed", "Täckning saknas, betalningen har inte genomförts.", day),
    ]
    shared = {"kind": "payment", "payer_bankgiro": None, "reference_code": "2", "extra_references": [], "message": "Autogiro"}
    shared |= {"payer_org_number": None, "bgc_serial": None}
    assert result["settlement"] == [
      {
        "bankgiro": PAYEE_BG,
        "bank_account": "30001234567",
        "date": "2026-11-30",
        "serial": "00021",
        "amount": 1500,
        "currency": "SEK",
        "payments": [
          {**shared, "amount": 1000, "reference": "10017", "payer_name": "Kund 1001"},
          {**shared, "amount": 500, "reference": "10025", "payer_name": "Kund 1002"},
        ],
      }
    ]
    summary = {"debited": 2, "failed": 1, "retry": 0, "rejected": 0, "refunded": 0, "unknown": 0, "settled_amount": 1500}
    assert await ag.files() == [("from_bankgirot", "payment_specification", SPECIFICATION, summary)]

  async def test_previews_without_writing_anything(self, ag: Reports) -> None:
    await ag.agreement()
    await ag.three_debits()
    result = await ag.read(SPECIFICATION, apply=False)
    assert (result["ok"], result["applied"], result["file_id"]) == (True, False, None)
    assert [d["outcome"] for d in result["debits"]] == ["debited", "debited", "failed"]
    assert await ag.debits() == UNTOUCHED
    assert await ag.files() == []

  async def test_read_again_writes_nothing_but_hands_back_the_deposit(self, ag: Reports) -> None:
    await ag.agreement()
    await ag.three_debits()
    first = await ag.read(SPECIFICATION)
    before = await ag.debits()
    result = await ag.read(SPECIFICATION)
    assert (result["ok"], result["repeat"], result["file_id"]) == (True, True, first["file_id"])
    assert [p["payer_name"] for p in result["settlement"][0]["payments"]] == ["Kund 1001", "Kund 1002"]
    assert await ag.debits() == before
    assert len(await ag.files()) == 1

  async def test_reports_a_debit_it_does_not_know_without_touching_anything(self, ag: Reports) -> None:
    await ag.agreement()
    await ag.debit("5501", "99999", "1009")
    result = await ag.read(SPECIFICATION)
    assert [d["outcome"] for d in result["debits"]] == ["unknown"] * 3
    assert await ag.debits() == [("5501", "sent", None, None)]

  async def test_a_retry_stays_sent_and_a_refund_marks_its_debit_refunded(self, ag: Reports) -> None:
    """Added in the port."""
    await ag.agreement()
    await ag.debit("5501", "10017", "1001")
    await ag.debit("5502", "10025", "1002", status="debited")
    content = specification(
      deposit("20261130", "00000", 0, 0),
      payment("20261130", "5501", 100000, "10017", "9"),
      *refund("20261201", "5502", 50000, "10025", "02"),
      spec_end(1, 0, 1, 1),
    )
    result = await ag.read(content)
    assert (result["issues"], result["settlement"]) == ([], [])
    assert [(d["outcome"], d["amount"], d["date"]) for d in result["debits"]] == [("retry", 1000, "2026-11-30"), ("refunded", 500, "2026-12-01")]
    [retried, refunded] = await ag.debits()
    assert (retried[1], retried[2].startswith("Förnyad täckning")) == ("sent", True)
    assert refunded == ("5502", "refunded", "Återbetald till betalaren: Medgivande har återkallats.", date(2026, 12, 1))


class TestAvvisadeBetalningar:
  async def test_marks_each_debit_rejected_with_bankgirots_reason(self, ag: Reports) -> None:
    """Added in the port."""
    await ag.agreement()
    await ag.debit("5501", "10017", "1001")

    def rejected(payer: str, ore: int, reference: str, comment: str) -> str:
      return record("82", (3, "20261130"), (15, zero(payer, 16)), (31, zero(ore, 12)), (43, reference), (59, comment))

    end = record("09", (3, "20261127"), (11, "9900"), (15, zero(0, 18)), (33, zero(2, 6)), (39, zero(130000, 12)))
    opening = report_opening("AVVISADE BET UPPDR", "20261127")
    content = report_file(opening, rejected("5501", 100000, "10017", "02"), rejected("5509", 30000, "10090", "98"), end)
    result = await ag.read(content)
    assert (result["issues"], [d["outcome"] for d in result["debits"]]) == ([], ["rejected", "unknown"])
    assert result["debits"][1]["status_text"] == "Kommentarskod 98"
    [debit] = await ag.debits()
    assert debit == ("5501", "rejected", result["debits"][0]["status_text"], date(2026, 11, 27))
    assert (await ag.files())[0][2] == content


class TestRefusals:
  async def test_the_old_layout_and_a_file_that_is_no_autogiro_report(self, ag: Reports) -> None:
    await ag.agreement()
    old_layout = report_file(record("01", (3, "20261130"), (11, "AUTOGIRO"), (19, "9900")))
    assert await ag.read(old_layout) == {"ok": False, "code": "AUTOGIRO_REPORT_OLD_LAYOUT"}
    assert await ag.read("hello\r\n") == {"ok": False, "code": "AUTOGIRO_REPORT_UNKNOWN"}
    # Added in the port: a report v1 has no use for is named.
    other = {"ok": False, "code": "AUTOGIRO_REPORT_UNKNOWN", "details": {"report": "MAKULERADE UPPDRAG"}}
    assert await ag.read(report_file(report_opening("MAKULERADE UPPDRAG"))) == other

  async def test_another_bankgiro_no_agreement_and_a_mandate_report_read_twice(self, ag: Reports) -> None:
    assert await ag.read(SPECIFICATION) == {"ok": False, "code": "AUTOGIRO_SETTINGS_MISSING"}
    await ag.agreement(PAYER_BG_DIGITS)
    assert await ag.read(SPECIFICATION) == {"ok": False, "code": "AUTOGIRO_REPORT_WRONG_BANKGIRO", "details": {"bankgiro": PAYEE_BG}}
    await ag.agreement()
    content = notice(tk73("7001", "04", "32"))
    assert (await ag.read(content))["ok"]
    assert await ag.read(content) == {"ok": False, "code": "AUTOGIRO_REPORT_ALREADY_IMPORTED"}

  async def test_to_apply_a_file_with_errors_but_previews_it(self, ag: Reports) -> None:
    await ag.agreement()
    broken = specification(deposit("20261130", "00021", 999, 1), payment("20261130", "5501", 100000, "10017", "0"), spec_end(1, 1))
    refused = await ag.read(broken)
    assert (refused["code"], [i["line"] for i in refused["details"]["issues"]]) == ("AUTOGIRO_REPORT_HAS_ERRORS", [2])
    preview = await ag.read(broken, apply=False)
    assert (preview["ok"], preview["settlement"]) == (True, [])

  async def test_a_caller_who_may_not_write_the_company(self, ag: Reports, session: AsyncSession) -> None:
    """Added in the port: the tables' INSERT and UPDATE policies."""
    await ag.agreement()
    debit = await ag.debit("5501", "10017", "1001")
    viewer = await insert_user(session)
    await insert_company_member(session, ag.company, viewer, "viewer")
    async with as_user(session, viewer, ag.company):
      with pytest.raises(RpcError, match="unauthorized"):
        await ag.read(SPECIFICATION)
      with pytest.raises(RpcError, match="unauthorized"):
        await report.mark_debits_debited(session, ag.company, [debit], "2026-11-30")
    assert (await ag.files(), await ag.debits()) == ([], [UNTOUCHED[0]])


class TestMedgivandenViaInternetbanken:
  async def test_previews_each_payer_with_the_customer_whose_number_it_typed_approve_by_default(self, ag: Reports) -> None:
    await ag.agreement()
    eva = await ag.customer("Eva Ek", customer_number="7001")
    result = await ag.read(INTERNET_BANK, apply=False)
    keys = ("payer_number", "payer_name", "customer_id", "customer_name", "linked", "decision", "answerable", "status")
    assert [tuple(m[k] for k in keys) for m in result["mandates"]] == [
      ("7001", "Eva Ek", eva, "Eva Ek", True, "approve", True, "pending"),
      ("7002", "Olle Ost", None, None, False, "approve", True, "pending"),
    ]
    assert result["answer_file"] is None
    assert await ag.mandates() == []

  async def test_finds_the_customer_by_the_identity_in_whichever_form_the_card_holds_it(self, ag: Reports) -> None:
    await ag.agreement()
    card = await ag.customer("Eva Ek", org_number="800161-1234", customer_type="swedish_business")
    # A fabricated samordningsnummer in place of the fixture's number.
    result = await ag.read(INTERNET_BANK.replace("198001011234", "198001611234"), apply=False)
    assert (result["mandates"][0]["payer_number"], result["mandates"][0]["customer_id"]) == ("7001", card)

  async def test_writes_the_answer_file_and_never_stores_it(self, ag: Reports) -> None:
    await ag.agreement()
    eva = await ag.customer("Eva Ek", customer_number="7001")
    result = await ag.read(INTERNET_BANK, decisions={"7001": "approve", "7002": "reject"})
    lines = [line for line in result["answer_file"]["content"].split("\r\n") if line]
    assert result["answer_file"]["filename"] == "autogiro-medgivandesvar-2026-11-30.txt"
    assert len(lines) == 3
    assert lines[1] == f"04{BG10}{zero('7001', 16)}3000{zero('1234567', 12)}198001011234{' ' * 24}"
    assert lines[2][76:78] == "AV"
    assert await ag.mandates() == [("7001", "active", eva, "internet_bank", "Eva Ek"), ("7002", "rejected", None, "internet_bank", "Olle Ost")]
    summary = {"mandates": 2, "active": 1, "pending": 0, "cancelled": 0, "rejected": 1, "linked": 1}
    assert await ag.files() == [("from_bankgirot", "internet_bank_mandates", None, summary)]

    # Added in the port: answered again, a mandate that stands is left as it is and gets no answer.
    again = await ag.read(INTERNET_BANK, decisions={"7001": "approve", "7002": "approve"})
    assert (again["repeat"], again["file_id"], again["mandates"][0]["status"]) == (True, result["file_id"], None)
    assert [line[12:28] for line in again["answer_file"]["content"].split("\r\n")[1:-1]] == [zero("7002", 16)]
    assert [m[1] for m in await ag.mandates()] == ["active", "active"]

  async def test_warns_about_a_payer_it_cannot_answer(self, ag: Reports) -> None:
    """Added in the port."""
    await ag.agreement()
    await ag.mandate("7002")
    content = internet_bank(tk52("7001", "", ""), tk52("7002", "3000000007654321", "198502022345"), record("52", (3, BG10), (13, "KUND 12")))
    result = await ag.read(content, decisions={"7001": "approve"})
    assert [(i["line"], i["severity"]) for i in result["issues"]] == [(2, "warning"), (4, "warning")]
    assert "betalarnummer 7001 saknar konto eller personnummer" in result["issues"][0]["message"]
    assert (result["mandates"][0]["answerable"], result["answer_file"]) == (False, None)
    # A mandate that stands has no decision to offer.
    assert "decision" not in result["mandates"][1]


class TestMedgivandeavisering:
  async def test_activates_a_new_mandate_and_links_it_and_cancels_one_the_payer_ended(self, ag: Reports) -> None:
    await ag.agreement()
    olle = await ag.customer("Olle Ost")
    await ag.mandate("7002", olle, payer_name="Olle O")
    eva = await ag.customer("Eva Ek", customer_number="7001")
    result = await ag.read(notice(tk73("7001", "04", "32"), tk73("7002", "46", "02")))
    assert [(m["payer_number"], m["status"], m["previous_status"], m["customer_id"]) for m in result["mandates"]] == [
      ("7001", "active", None, eva),
      ("7002", "cancelled", "active", olle),
    ]
    assert await ag.mandates() == [("7001", "active", eva, "notice", None), ("7002", "cancelled", olle, "manual", "Olle O")]
    changed = await ag.rows("autogiro_mandates", "status_changed_on", "payer_number")
    assert changed == [(date(2026, 11, 3),), (date(2026, 11, 3),)]

  async def test_never_creates_a_mandate_it_only_hears_was_cancelled(self, ag: Reports) -> None:
    await ag.agreement()
    assert (await ag.read(notice(tk73("7009", "46", "02"))))["mandates"][0]["status"] == "cancelled"
    assert await ag.mandates() == []

  async def test_leaves_a_second_payer_for_the_same_customer_unlinked(self, ag: Reports) -> None:
    """Added in the port: one active mandate per customer; two customers with the payer's number link to neither."""
    await ag.agreement()
    eva = await ag.customer("Eva Ek", customer_number="7001")
    await ag.mandate("9", eva)
    for name in ("A", "B"):
      await ag.customer(name, customer_number="7003")
    result = await ag.read(notice(tk73("7001", "04", "32"), tk73("7003", "42", "10")))
    assert [(m["customer_id"], m["linked"]) for m in result["mandates"]] == [(None, False), (None, False)]
    assert [(m[0], m[1]) for m in await ag.mandates()] == [("7001", "active"), ("7003", "active"), ("9", "active")]


class TestMedgivanderegistret:
  async def test_brings_the_mandates_bankgirot_holds_along(self, ag: Reports) -> None:
    """Added in the port."""
    await ag.agreement()
    eva = await ag.customer("Eva Ek", customer_number="7001")

    def registered(payer: str, changed: str, status: str) -> str:
      return f"{BG10}198001011234{zero(payer, 16)}12620250102{changed}{status}{' ' * 6}3000000001234567"

    result = await ag.read(report_file(registered("7001", "00000000", "1"), registered("7002", "20260203", "2")))
    assert (result["kind"], result["issues"]) == ("mandate_register", [])
    assert [m[:4] for m in await ag.mandates()] == [("7001", "active", eva, "register"), ("7002", "pending", None, "register")]
    assert await ag.rows("autogiro_mandates", "status_changed_on", "payer_number") == [(date(2025, 1, 2),), (date(2026, 2, 3),)]


class TestDepositsFromOwnDebits:
  async def test_offers_each_payment_days_sent_debits_as_one_deposit(self, ag: Reports) -> None:
    await ag.agreement()
    first = await ag.debit("1", "10017", "1001")
    second = await ag.debit("2", "10025", "1002", amount="500.50")
    third = await ag.debit("3", "10033", "1003", amount="300", day="2026-12-01")
    await ag.debit("4", "10041", "1004", day="2026-12-02")
    await ag.debit("5", "10058", "1005", status="failed")
    result = await report.deposits_from_own_debits(ag.session, ag.company, "2026-12-01")
    assert [sorted(ids) for ids in result["debit_ids"]] == [sorted([first, second]), [third]]
    assert [(d["date"], d["amount"], d["bankgiro"]) for d in result["deposits"]] == [
      ("2026-11-30", Decimal("1500.50"), PAYEE_BG),
      ("2026-12-01", 300, PAYEE_BG),
    ]
    references = {first: "10017", second: "10025", third: "10033"}
    for deposit_, ids in zip(result["deposits"], result["debit_ids"], strict=True):
      assert [p["reference"] for p in deposit_["payments"]] == [references[i] for i in ids]
    assert result["deposits"][1]["payments"][0]["payer_name"] == "Kund 1003"

  async def test_needs_the_agreement_and_marks_only_debits_still_sent_as_debited(self, ag: Reports) -> None:
    assert await report.deposits_from_own_debits(ag.session, ag.company, "2026-12-01") == {"ok": False, "code": "AUTOGIRO_SETTINGS_MISSING"}
    sent = await ag.debit("1", "10017", "1001")
    failed = await ag.debit("2", "10025", "1002", status="failed")
    await ag.debit("3", "10033", "1003")
    await report.mark_debits_debited(ag.session, ag.company, [], "2026-11-30")
    await report.mark_debits_debited(ag.session, ag.company, [sent, failed, str(uuid4())], "2026-11-30")
    debited = ("1", "debited", "Insättningen finns på bankkontot med exakt dagens summa.", date(2026, 11, 30))
    assert await ag.debits() == [debited, ("2", "failed", None, None), ("3", "sent", None, None)]
