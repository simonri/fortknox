"""An approved supplier invoice from the inbox, and an approved change of a customer. Ports of src/lib/pending-operations/__tests__/
{create-supplier-invoice-from-inbox,customer-executor}.test.ts, on real rows and the real engine; only VIES is stood in for."""

import json
from collections.abc import Callable
from typing import Any

import pytest
import pytest_asyncio
from api.bookkeeping import supplier_invoice_entries
from api.operations import inbox_convert
from api.salary.personnummer import decrypt_personnummer, encrypt_personnummer
from api.tests.agent.commit_world import Approved, CommitWorld
from api.tests.agent.conftest import Calls, insert_row, scalars
from api.vat import service as vat

pytestmark = pytest.mark.asyncio

MISSING = "00000000-0000-4000-8000-000000000000"
OPERATION = "create_supplier_invoice_from_inbox"


def refusal(approved: Approved) -> tuple[Any, ...]:
  assert approved.row["status"] == "rejected"
  return approved.result["http_status"], approved.result.get("code")


def item(line_total: Any = 1000, account: str = "6530", vat_rate: Any = 0.25, vat_amount: Any = 250, **more: Any) -> dict[str, Any]:
  return {
    "description": "Konsulttjänst",
    "quantity": 1,
    "unit": "st",
    "unit_price": line_total,
    "line_total": line_total,
    "account_number": account,
    "vat_rate": vat_rate,
    "vat_amount": vat_amount,
    **more,
  }


class Inbox:
  """A supplier and a scanned invoice waiting in the inbox."""

  def __init__(self, world: CommitWorld) -> None:
    self.world = world
    self.supplier = self.document = self.id = ""

  async def set_up(self, *, supplier: dict[str, Any] | None = None, extracted: dict[str, Any] | None = None) -> None:
    world = self.world
    own = {"company_id": world.company, "user_id": world.tenant.user_id}
    self.supplier = await insert_row(world.session, "suppliers", **own, **{"name": "Acme AB", "supplier_type": "swedish_business", **(supplier or {})})
    self.document = await world.document()
    self.id = await world.inbox_item(document_id=self.document, **({"extracted_data": extracted} if extracted else {}))

  def params(self, *items: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    return {
      "inbox_item_id": self.id,
      "supplier_id": self.supplier,
      "document_id": self.document,
      "supplier_invoice_number": "INV-100",
      "invoice_date": "2026-05-15",
      "due_date": "2026-06-14",
      "currency": "SEK",
      "exchange_rate": None,
      "vat_treatment": "standard_25",
      "subtotal": 1000,
      "vat_amount": 250,
      "total": 1250,
      "notes": None,
      "items": list(items) or [item()],
      **overrides,
    }

  async def approve(self, *items: dict[str, Any], **overrides: Any) -> Approved:
    return await self.world.approve(OPERATION, self.params(*items, **overrides))

  async def register(self, *items: dict[str, Any], **overrides: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """Approve it: what the approval answered, and the stored invoice."""
    data = await self.world.done(OPERATION, self.params(*items, **overrides))
    return data, await self.world.row("supplier_invoices", data["supplier_invoice_id"])

  async def items(self, invoice: dict[str, Any]) -> list[dict[str, Any]]:
    sql = "SELECT row_to_json(i) FROM supplier_invoice_items i WHERE supplier_invoice_id = CAST(:id AS uuid) ORDER BY sort_order"
    return await scalars(self.world.session, sql, id=str(invoice["id"]))

  async def nothing_registered(self) -> bool:
    world = self.world
    assert (await world.row("invoice_inbox_items", self.id))["created_supplier_invoice_id"] is None
    return await world.count("supplier_invoices") == 0 and await world.count("journal_entries") == 0


def amounts(row: dict[str, Any], *names: str) -> tuple[float, ...]:
  return tuple(float(row[name]) for name in names or ("subtotal", "vat_amount", "total", "remaining_amount"))


@pytest_asyncio.fixture
async def inbox(world: CommitWorld) -> Inbox:
  await world.chart("2440", "2614", "2641", "2645", "3740", "4010", "4415", "4515", "4531", "4535", "5010", "5020", "5710", "6530", "6540", "6570")
  inbox = Inbox(world)
  await inbox.set_up()
  return inbox


def tampering(monkeypatch: pytest.MonkeyPatch, table: str, **broken: Any) -> None:
  """The conversion's insert into `table`, with columns the database refuses."""
  real = inbox_convert.insert_rows

  async def insert(session: Any, into: str, rows: Any, **options: Any) -> Any:
    if into == table:
      rows = [{**row, **broken} for row in rows] if isinstance(rows, list) else {**rows, **broken}
    return await real(session, into, rows, **options)

  monkeypatch.setattr(inbox_convert, "insert_rows", insert)


class TestRegisters:
  async def test_books_it_links_the_document_and_closes_what_waited_for_the_same_item(
    self, world: CommitWorld, inbox: Inbox, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    decision, superseded = Calls(), Calls(0)
    monkeypatch.setattr(inbox_convert.agent, "record_inbox_decision", decision)
    monkeypatch.setattr(inbox_convert.agent, "reject_superseded_inbox_conversions", superseded)
    data, row = await inbox.register()
    entry = str(data["registration_journal_entry_id"])
    assert (data["inbox_item_id"], data["arrival_number"], "warnings" in data) == (inbox.id, row["arrival_number"], False)
    assert (row["reverse_charge"], amounts(row), str(row["document_id"])) == (False, (1000, 250, 1250, 1250), inbox.document)
    assert await world.lines(entry) == {"2440": -1250, "2641": 250, "6530": 1000}
    document = await world.row("document_attachments", inbox.document)
    # Booked from the document inside an approval of a staged operation.
    assert (str(document["journal_entry_id"]), document["link_basis"]) == (entry, "agent_proposed_user_approved")
    assert str((await world.row("invoice_inbox_items", inbox.id))["created_supplier_invoice_id"]) == str(row["id"])
    # An operation staged twice for the item waits for no second approval (crm#1074); agent.api.24 ports what rejects it.
    assert [args[2:] for args, _ in superseded.seen] == [(inbox.id, str(row["id"]))]
    # The registration is recorded against the model's reading of the underlag.
    ((_, _, outcome, _, checks), _) = decision.seen[0]
    assert (outcome["supplier_invoice_id"], outcome["journal_entry_id"]) == (str(row["id"]), entry)
    assert checks == [{"id": name, "result": "pass", "detail": None} for name in ("already_booked", "payee_alert")]

  async def test_an_item_registered_already_answers_its_invoice(self, world: CommitWorld, inbox: Inbox) -> None:
    _, row = await inbox.register()
    data = await world.done(OPERATION, inbox.params(supplier_invoice_number="INV-101"))
    assert (str(data["supplier_invoice_id"]), data["idempotent"]) == (str(row["id"]), True)
    assert (await world.count("supplier_invoices"), await world.count("journal_entries")) == (1, 1)

  @pytest.mark.parametrize("settings", [{"accounting_method": "cash"}, {"defer_invoice_booking": True}])
  async def test_books_nothing_yet_when_the_company_books_later(self, world: CommitWorld, inbox: Inbox, settings: dict[str, Any]) -> None:
    await world.settings(**settings)
    data, row = await inbox.register()
    assert (data["registration_journal_entry_id"], await world.count("journal_entries")) == (None, 0)
    # The payment's verifikat takes the document from the invoice.
    assert str(row["document_id"]) == inbox.document
    assert (await world.row("document_attachments", inbox.document))["journal_entry_id"] is None

  async def test_an_eu_goods_acquisition_is_booked_under_kontantmetoden_too(self, world: CommitWorld, inbox: Inbox) -> None:
    """ML 2023:200 7 kap. 26 §: its moms belongs to the invoice's period whatever the method."""
    await world.settings(accounting_method="cash")
    await inbox.set_up(supplier={"name": "EU Vendor SA", "supplier_type": "eu_business", "country": "FR"})
    goods = {"vat_treatment": "reverse_charge", "reverse_charge_kind": "eu_goods", "vat_amount": 0, "total": 1000}
    data, row = await inbox.register(item(account="4515", vat_rate=0, vat_amount=0), **goods)
    assert (row["reverse_charge"], row["reverse_charge_kind"]) == (True, "eu_goods")
    assert (await world.lines(data["registration_journal_entry_id"]))["2440"] == -1000

  async def test_the_dimensions_of_the_invoice_and_its_lines(self, inbox: Inbox) -> None:
    lines = [item(dimensions={"6": "P001"}), item(100, "5710", vat_amount=25)]
    _, row = await inbox.register(*lines, default_dimensions={"1": "KS01"}, subtotal=1100, vat_amount=275, total=1375)
    assert (row["default_dimensions"], [line["dimensions"] for line in await inbox.items(row)]) == ({"1": "KS01"}, [{"6": "P001"}, {}])

  async def test_a_bag_that_is_none_is_no_bag(self, inbox: Inbox) -> None:
    _, row = await inbox.register(item(dimensions={"1": ""}), default_dimensions={"0": "X"})
    assert (row["default_dimensions"], [line["dimensions"] for line in await inbox.items(row)]) == ({}, [{}])

  @pytest.mark.parametrize(("staged", "stored"), [({"payment_reference": " 4711000012345 "}, "4711000012345"), ({}, None)])
  async def test_the_ocr(self, inbox: Inbox, staged: dict[str, Any], stored: str | None) -> None:
    assert (await inbox.register(**staged))[1]["payment_reference"] == stored


class TestPayee:
  """accounted#15: the account the document states, read from the item and never from what was staged."""

  SCANNED = {"supplier": {"name": "Acme AB", "bankgiro": "5050-1055"}}

  async def card(self, world: CommitWorld, inbox: Inbox) -> Any:
    return (await world.row("suppliers", inbox.supplier))["bankgiro"]

  async def test_fills_the_bankgiro_the_card_lacks(self, world: CommitWorld, inbox: Inbox) -> None:
    await inbox.set_up(extracted=self.SCANNED)
    data, row = await inbox.register()
    assert (await self.card(world, inbox), row["payee_bankgiro"], "warnings" in data) == ("5050-1055", "5050-1055", False)

  async def test_one_that_differs_from_the_card_stays_on_the_invoice(self, world: CommitWorld, inbox: Inbox) -> None:
    await inbox.set_up(supplier={"bankgiro": "5805-6201"}, extracted=self.SCANNED)
    data, row = await inbox.register()
    assert (await self.card(world, inbox), row["payee_bankgiro"]) == ("5805-6201", "5050-1055")
    assert (row["payee_plusgiro"], row["payee_iban"], row["payee_bic"]) == (None, None, None)
    assert [warning["code"] for warning in data["warnings"]] == ["SUPPLIER_PAYEE_CHANGED"]

  async def test_what_was_staged_before_is_not_read(self, world: CommitWorld, inbox: Inbox) -> None:
    iban = "SE4550000000058398257466"
    await inbox.set_up(supplier={"bankgiro": "5805-6201"}, extracted={"supplier": {**self.SCANNED["supplier"], "iban": iban}})
    data, row = await inbox.register(supplier_payment_details={"iban": iban})
    assert (row["payee_bankgiro"], row["payee_iban"], await self.card(world, inbox)) == ("5050-1055", iban, "5805-6201")
    assert [warning["code"] for warning in data["warnings"]] == ["SUPPLIER_PAYEE_CHANGED"]


class TestVat:
  async def test_reverse_charge_registers_the_net_whatever_was_staged(self, world: CommitWorld, inbox: Inbox) -> None:
    """Feedback 366701: a payable of the gross left the reskontra above the 2440 the verifikat credited."""
    await inbox.set_up(supplier={"name": "Anthropic, PBC", "supplier_type": "non_eu_business", "country": "US"})
    gross = {"vat_treatment": "reverse_charge", "subtotal": 1149, "vat_amount": 229.8, "total": 1149}
    data, row = await inbox.register(item(919.2, "6540", vat_amount=229.8), **gross)
    assert (row["reverse_charge"], amounts(row)) == (True, (919.2, 0, 919.2, 919.2))
    assert amounts(row, "subtotal_sek", "vat_amount_sek", "total_sek") == (919.2, 0, 919.2)
    (line,) = await inbox.items(row)
    assert amounts(line, "vat_rate", "vat_amount") == (0, 0)
    assert float((await world.lines(data["registration_journal_entry_id"]))["2440"]) == -919.2

  @pytest.mark.parametrize("treatment", ["exempt", "export"])
  async def test_a_supply_without_moms_carries_none(self, inbox: Inbox, treatment: str) -> None:
    """Issue #2553: 25 % left on a stale operation."""
    _, row = await inbox.register(item(account="6570"), vat_treatment=treatment)
    assert (row["vat_treatment"], amounts(row)) == (treatment, (1000, 0, 1000, 1000))
    assert amounts((await inbox.items(row))[0], "vat_rate", "vat_amount") == (0, 0)

  async def test_a_rate_in_percent_is_read_as_one_and_a_foreign_rate_as_none(self, inbox: Inbox) -> None:
    """Issue #310: 25 stored as it was would book 2500 % moms."""
    lines = [item(vat_rate=25), item(500, "4531", vat_rate=0.19, vat_amount=0)]
    _, row = await inbox.register(*lines, subtotal=1500, total=1750)
    assert [amounts(line, "vat_rate", "vat_amount") for line in await inbox.items(row)] == [(0.25, 250), (0, 0)]

  @pytest.mark.parametrize(
    ("registered", "line", "header", "booked"),
    [
      # Feedback 708521: who cannot reclaim the 500 has it as a cost.
      (False, (2500, 2500, 0, 0), (2500, 0, 2500, 2500), {"2440": -2500, "5010": 2500}),
      (True, (2000, 2000, 0.25, 500), (2000, 500, 2500, 2500), {"2440": -2500, "2641": 500, "5010": 2000}),
    ],
  )
  async def test_moms_is_a_cost_for_who_cannot_reclaim_it(
    self, world: CommitWorld, inbox: Inbox, registered: bool, line: tuple[float, ...], header: tuple[float, ...], booked: dict[str, int]
  ) -> None:
    await world.settings(vat_registered=registered)
    data, row = await inbox.register(item(2000, "5010", vat_amount=500), subtotal=2000, vat_amount=500, total=2500)
    assert (row["vat_treatment"], amounts(row)) == ("standard_25", header)
    assert amounts(row, "subtotal_sek", "vat_amount_sek", "total_sek") == header[:3]
    (stored,) = await inbox.items(row)
    assert amounts(stored, "unit_price", "line_total", "vat_rate", "vat_amount") == line
    assert await world.lines(data["registration_journal_entry_id"]) == booked


class TestTotals:
  STALE = {"subtotal": 1205.1, "vat_amount": 353.16, "total": 1488}
  """Feedback 983757: a line printed incl. moms staged as net, next to the document's own totals."""
  LINES = (item(1412.62, "5020", vat_amount=353.16), item(75, "6570", 0, 0))

  async def test_a_staged_oresavrundning_credits_2440_with_what_was_billed(self, world: CommitWorld, inbox: Inbox) -> None:
    lines = [item(353191.16, "4010", vat_amount=88297.79), item(2702.96, "4010", 0, 0), item(0.09, "3740", 0, 0)]
    data, row = await inbox.register(*lines, subtotal=355894.21, vat_amount=88297.79, total=444192)
    assert amounts(row) == (355894.21, 88297.79, 444192, 444192)
    assert amounts((await inbox.items(row))[2], "line_total", "vat_rate", "vat_amount") == (0.09, 0, 0)
    booked = await world.lines(data["registration_journal_entry_id"])
    assert [float(booked[account]) for account in ("3740", "2641", "2440")] == [0.09, 88297.79, -444192]

  async def test_refuses_lines_that_do_not_make_the_total(self, inbox: Inbox) -> None:
    approved = await inbox.approve(*self.LINES, **self.STALE)
    assert refusal(approved) == (400, "SI_CREATE_TOTALS_MISMATCH")
    assert "stämmer inte med fakturans totalbelopp" in approved.result["error"]
    assert "1840.78" in approved.result["error"]
    assert await inbox.nothing_registered()

  async def test_the_same_invoice_staged_right(self, world: CommitWorld, inbox: Inbox) -> None:
    lines = [item(1130.1, "5020", vat_amount=282.52), self.LINES[1], item(0.38, "3740", 0, 0)]
    data, row = await inbox.register(*lines, subtotal=1205.48, vat_amount=282.52, total=1488)
    assert amounts(row) == (1205.48, 282.52, 1488, 1488)
    booked = await world.lines(data["registration_journal_entry_id"])
    assert [float(booked[account]) for account in ("2641", "3740", "2440")] == [282.52, 0.38, -1488]

  async def test_rounding_per_line_passes_and_the_payable_is_what_2440_is_credited(self, world: CommitWorld, inbox: Inbox) -> None:
    data, row = await inbox.register(*[item(9.98, "4010", vat_amount=2.5) for _ in range(120)], subtotal=1197.6, vat_amount=300, total=1497)
    assert float(row["total"]) == 1497.6
    assert float((await world.lines(data["registration_journal_entry_id"]))["2440"]) == -1497.6

  async def test_reverse_charge_makes_the_header_from_the_lines(self, inbox: Inbox) -> None:
    _, row = await inbox.register(*self.LINES, **self.STALE, vat_treatment="reverse_charge")
    assert amounts(row)[:3] == (1487.62, 0, 1487.62)


class TestRefuses:
  @pytest.mark.parametrize(
    "extracted",
    [
      {"documentKind": "credit_note", "totals": {"total": 1250}},
      {"documentKind": "supplier_invoice", "totals": {"subtotal": -1000, "vatAmount": -250, "total": 1250}},
    ],
  )
  async def test_an_item_that_reads_as_a_credit_note(self, inbox: Inbox, extracted: dict[str, Any]) -> None:
    await inbox.set_up(extracted=extracted)
    assert refusal(await inbox.approve())[1] == "INBOX_ITEM_IS_CREDIT_NOTE"
    assert await inbox.nothing_registered()

  async def test_amounts_below_zero(self, inbox: Inbox) -> None:
    assert refusal(await inbox.approve(subtotal=-1000, vat_amount=-250, total=-1250))[1] == "INBOX_ITEM_IS_CREDIT_NOTE"
    assert await inbox.nothing_registered()

  async def test_an_item_or_a_supplier_that_is_gone(self, inbox: Inbox) -> None:
    for gone, code in (("inbox_item_id", "INBOX_ITEM_NOT_FOUND"), ("supplier_id", "SUPPLIER_NOT_FOUND")):
      approved = await inbox.approve(**{gone: MISSING})
      assert (refusal(approved), approved.result["status"]) == ((404, code), "rejected")
    assert await inbox.nothing_registered()

  async def test_a_number_the_supplier_has_used(self, world: CommitWorld, inbox: Inbox) -> None:
    await inbox.register()
    inbox.id = await world.inbox_item()
    approved = await inbox.approve(document_id=None)
    assert (refusal(approved), approved.result["status"]) == ((409, "SI_CREATE_DUPLICATE_INVOICE_NUMBER"), "rejected")
    assert "finns redan" in approved.result["error"]
    assert await world.count("supplier_invoices") == 1

  @pytest.mark.parametrize(
    ("params", "code", "says"),
    [
      ({"subtotal": "not a number", "vat_amount": None, "total": None}, None, "finite numbers"),
      ({"supplier_id": None, "items": None}, "SI_CREATE_INVALID_INPUT", ""),
      ({"due_date": None}, "SI_CREATE_INVALID_INPUT", "due_date"),
    ],
  )
  async def test_params_that_make_no_invoice(self, inbox: Inbox, monkeypatch: pytest.MonkeyPatch, params: dict[str, Any], code: str | None, says: str) -> None:
    drawn = Calls(1)
    monkeypatch.setattr(inbox_convert.supplier_invoices, "get_next_arrival_number", drawn)
    approved = await inbox.approve(**params)
    assert (refusal(approved), says in approved.result["error"], drawn.seen) == ((400, code), True, [])

  @pytest.mark.parametrize("account", [..., None, "", "65400", 6530])
  async def test_a_line_without_an_account(self, inbox: Inbox, monkeypatch: pytest.MonkeyPatch, account: Any) -> None:
    """Never a guess: it was once booked to 4000."""
    drawn = Calls(1)
    monkeypatch.setattr(inbox_convert.supplier_invoices, "get_next_arrival_number", drawn)
    line = {**item(), "account_number": account}
    if account is ...:
      del line["account_number"]
    approved = await inbox.approve(line)
    assert (refusal(approved), "saknar konto" in approved.result["error"], drawn.seen) == ((400, "SI_CREATE_ITEM_ACCOUNT_MISSING"), True, [])
    assert await inbox.nothing_registered()


class TestFailedWrites:
  @pytest.mark.parametrize(
    ("broken", "says"),
    [
      ({"due_date": None}, ("due_date", "23502")),
      ({"reverse_charge_kind": "nonsense"}, ("supplier_invoices_reverse_charge_kind_check", "23514")),
    ],
  )
  async def test_a_value_the_database_refuses_is_named(
    self, inbox: Inbox, monkeypatch: pytest.MonkeyPatch, broken: dict[str, Any], says: tuple[str, ...]
  ) -> None:
    tampering(monkeypatch, "supplier_invoices", **broken)
    approved = await inbox.approve()
    assert refusal(approved) == (400, "SI_CREATE_INVALID_INPUT")
    assert all(text in approved.result["error"] for text in says), approved.result["error"]
    # The row Postgres echoes never reaches the caller.
    assert "Failing row" not in approved.result["error"]

  async def test_any_other_failure_is_a_plain_one(self, inbox: Inbox, monkeypatch: pytest.MonkeyPatch) -> None:
    tampering(monkeypatch, "supplier_invoices", no_such_column=1)
    approved = await inbox.approve()
    assert (refusal(approved), approved.result["error"]) == ((500, None), "Failed to create supplier invoice")

  async def test_no_invoice_is_left_without_its_lines(self, inbox: Inbox, monkeypatch: pytest.MonkeyPatch) -> None:
    tampering(monkeypatch, "supplier_invoice_items", no_such_column=1)
    assert refusal(await inbox.approve())[0] == 500
    assert await inbox.nothing_registered()

  async def test_no_invoice_is_left_without_its_verifikat(self, inbox: Inbox, monkeypatch: pytest.MonkeyPatch) -> None:
    """An orphan would understate the leverantörsskuld."""
    monkeypatch.setattr(supplier_invoice_entries, "create_supplier_invoice_registration_entry", Calls(RuntimeError("balance check failed")))
    assert refusal(await inbox.approve())[0] == 500
    assert await inbox.nothing_registered()


PERSONAL_NUMBER = "19900101-1234"
"""Synthetic."""


class TestUpdateCustomer:
  @pytest.fixture
  def vies(self, monkeypatch: pytest.MonkeyPatch) -> Calls:
    vies = Calls()
    monkeypatch.setattr(vat, "validate_vat_number", vies)
    return vies

  async def update(self, world: CommitWorld, customer: str, **changes: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    data = await world.done("update_customer", {"customer_id": customer, "changes": changes})
    return data, await world.row("customers", customer)

  async def test_answers_the_record_gnubok_get_customer_reads(self, world: CommitWorld) -> None:
    customer = await world.customer()
    changes = {"contact_person": "Anna Andersson", "invoice_email_cc_addresses": ["ekonomi@kund.example"], "city": "New City", "default_payment_terms": 14}
    data, row = await self.update(world, customer, **changes)
    assert {name: data[name] for name in changes} == changes == {name: row[name] for name in changes}
    assert (data["customer_id"], data["invoice_email_bcc_addresses"], data["personal_number_masked"]) == (customer, None, None)
    # The record's own fields: nothing of the scoping, and no raw key.
    assert not {"id", "user_id", "company_id", "vat_number_validated_at", "personal_number"} & data.keys()

  @pytest.fixture
  def eu(self, world: CommitWorld) -> Callable[..., Any]:
    return lambda **columns: world.customer(**{"customer_type": "eu_business", "country": "FR", "vat_number": "FR40303265045", **columns})

  async def test_a_new_eu_number_is_validated_again(self, world: CommitWorld, vies: Calls, eu: Callable[..., Any]) -> None:
    vies.result = {"valid": True, "name": "Test GmbH", "address": "Teststrasse 1", "country_code": "DE", "vat_number": "DE123456789"}
    data, row = await self.update(world, await eu(country="DE", vat_number=None), vat_number="DE123456789")
    assert (data["vat_number"], data["vat_number_validated"], row["vat_number_validated_at"] is not None) == ("DE123456789", True, True)
    assert vies.seen == [(("DE123456789",), {})]

  async def test_an_unreachable_vies_keeps_only_what_it_said_of_the_same_number(self, world: CommitWorld, vies: Calls, eu: Callable[..., Any]) -> None:
    customer = await eu(vat_number_validated=True)
    await world.execute("UPDATE customers SET vat_number_validated_at = now() WHERE id = :id", id=customer)
    vies.result = {"valid": False, "unavailable": True}
    for number, kept in (("FR40303265045", True), ("FR12345678901", False)):
      _, row = await self.update(world, customer, vat_number=number)
      assert (row["vat_number"], row["vat_number_validated"], row["vat_number_validated_at"] is not None) == (number, kept, kept)

  async def test_the_personnummer_is_stored_as_staged_and_shown_masked(self, world: CommitWorld) -> None:
    customer, encrypted = await world.customer(customer_type="individual"), encrypt_personnummer(PERSONAL_NUMBER)
    approved = await world.approve("update_customer", {"customer_id": customer, "changes": {"personal_number_encrypted": encrypted}})
    assert approved.data["personal_number_masked"] == "********-1234"
    assert (await world.row("customers", customer))["personal_number"] == encrypted
    for shown in (json.dumps(approved.result, default=str), json.dumps(approved.row["result_data"], default=str)):
      assert PERSONAL_NUMBER not in shown
      assert encrypted not in shown
    # Left alone by a change that does not name it, and cleared by null.
    assert (await self.update(world, customer, city="New City"))[1]["personal_number"] == encrypted
    data, row = await self.update(world, customer, personal_number_encrypted=None)
    assert (data["personal_number_masked"], row["personal_number"]) == (None, None)

  async def test_a_person_who_becomes_a_business_has_no_personnummer(self, world: CommitWorld) -> None:
    customer = await world.customer(customer_type="individual", personal_number=encrypt_personnummer(PERSONAL_NUMBER))
    _, row = await self.update(world, customer, customer_type="swedish_business")
    assert (row["customer_type"], row["personal_number"]) == ("swedish_business", None)

  @pytest.mark.parametrize(
    ("customer_type", "changes", "says"),
    [
      ("swedish_business", {"company_id": "other-company", "city": "New City"}, "nrecognized key"),
      ("individual", {"personal_number": PERSONAL_NUMBER, "city": "New City"}, "personal_number"),
      ("individual", {"personal_number_encrypted": PERSONAL_NUMBER, "city": "New City"}, "encrypted personal number"),
      ("individual", {"org_number": "556677-8899", "city": "New City"}, "privatperson har inget organisationsnummer"),
    ],
  )
  async def test_refuses_before_anything_is_written(self, world: CommitWorld, customer_type: str, changes: dict[str, Any], says: str) -> None:
    customer = await world.customer(customer_type=customer_type)
    approved = await world.approve("update_customer", {"customer_id": customer, "changes": changes})
    assert (approved.result["status"], approved.result["http_status"], says in approved.result["error"]) == ("failed", 400, True)
    row = await world.row("customers", customer)
    assert (row["city"], row["personal_number"], row["org_number"]) == (None, None, None)

  async def test_a_business_has_no_personnummer(self, world: CommitWorld) -> None:
    customer = await world.customer()
    changes = {"personal_number_encrypted": encrypt_personnummer(PERSONAL_NUMBER)}
    approved = await world.approve("update_customer", {"customer_id": customer, "changes": changes})
    assert (approved.result["status"], approved.result["http_status"], "Personnummer" in approved.result["error"]) == ("failed", 400, True)
    assert (await world.row("customers", customer))["personal_number"] is None

  async def test_a_personnummer_given_as_org_number_moves_to_its_field(self, world: CommitWorld) -> None:
    _, row = await self.update(world, await world.customer(customer_type="individual"), org_number=PERSONAL_NUMBER)
    assert (row["org_number"], decrypt_personnummer(row["personal_number"])) == (None, PERSONAL_NUMBER)

  async def test_a_customer_that_is_gone_is_proposed_again(self, world: CommitWorld) -> None:
    approved = await world.approve("update_customer", {"customer_id": MISSING, "changes": {"city": "New City"}})
    assert (approved.result["status"], approved.result["auto_rejected"], approved.result["http_status"]) == ("rejected", True, 404)
