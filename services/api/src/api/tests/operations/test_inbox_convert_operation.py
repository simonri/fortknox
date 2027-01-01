"""The one inbox conversion (port of src/lib/operations/__tests__/inbox-convert-default-dimensions.test.ts,
inbox-convert-document-vat.test.ts, inbox-convert-payee.test.ts, inbox-convert-registers-again.test.ts,
inbox-convert-reverse-charge.test.ts, inbox-convert-staged.test.ts and inbox-convert-verifikat.test.ts). On real rows: what
the TS read off the insert and update payloads is read back from the tables."""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import chart_vat_treatments, supplier_invoice_entries
from api.common.api_schemas.purchasing import CreateSupplierInvoiceSchema
from api.common.logger import create_logger
from api.documents import link_document
from api.documents.operation_context import OperationContext
from api.operations.inbox_convert import convert_inbox_item_to_supplier_invoice, staged_conversion
from api.operations.types import OperationOutcome
from api.tests.documents import test_pg_credited_underlag_registers_again as credited_underlag
from api.tests.fixtures.pg import insert_document, insert_posted_journal_entry, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class World:
  def __init__(self, session: AsyncSession, seeded: Any) -> None:
    self.session, self.seeded = session, seeded
    self.company, self.user = seeded.company_id, seeded.user_id
    self.supplier_id = self.item_id = ""

  async def settings(self, **columns: Any) -> None:
    row = {"accounting_method": "accrual", "defer_invoice_booking": False, "vat_registered": True, **columns}
    await self.session.execute(
      text(f"""
        INSERT INTO company_settings (company_id, user_id, {", ".join(row)}) VALUES (:c, :u, {", ".join(f":{k}" for k in row)})
        ON CONFLICT (company_id) DO UPDATE SET {", ".join(f"{k} = EXCLUDED.{k}" for k in row)}
      """),
      {"c": self.company, "u": self.user, **row},
    )

  async def _insert(self, table: str, row: dict[str, Any]) -> str:
    row = {"company_id": self.company, "user_id": self.user, **row}
    values = ", ".join(f"CAST(:{k} AS jsonb)" if isinstance(v, dict) else f":{k}" for k, v in row.items())
    params = {k: json.dumps(v) if isinstance(v, dict) else v for k, v in row.items()}
    return str(await scalar(self.session, f"INSERT INTO {table} ({', '.join(row)}) VALUES ({values}) RETURNING id", **params))

  async def set_up(self, *, supplier: dict[str, Any] | None = None, item: dict[str, Any] | None = None, settings: dict[str, Any] | None = None) -> None:
    await self.settings(**(settings or {}))
    self.supplier_id = await self._insert("suppliers", {"name": "Konsult AB", "supplier_type": "swedish_business", **(supplier or {})})
    self.item_id = await self._insert("invoice_inbox_items", {"status": "received", "source": "upload", **(item or {})})

  def body(self, **overrides: Any) -> CreateSupplierInvoiceSchema:
    return CreateSupplierInvoiceSchema.model_validate(
      {
        "supplier_id": self.supplier_id,
        "supplier_invoice_number": "F-1",
        "invoice_date": "2026-05-15",
        "due_date": "2026-06-14",
        "items": [{"description": "Rad", "amount": 1000, "account_number": "6530", "vat_rate": 0.25}],
        **overrides,
      }
    )

  async def convert(self, body: CreateSupplierInvoiceSchema | None = None, **options: Any) -> OperationOutcome:
    async def emit(_event: Any) -> None:
      return None

    ctx = OperationContext(session=self.session, company_id=self.company, user_id=self.user, log=create_logger("inbox-convert-test"))
    return await convert_inbox_item_to_supplier_invoice(ctx, self.item_id, body or self.body(), emit=emit, **options)

  async def preview(self, **overrides: Any) -> OperationOutcome:
    return await self.convert(self.body(**overrides), dry_run=True)

  async def invoices(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(text("SELECT * FROM supplier_invoices WHERE company_id = :c ORDER BY arrival_number"), {"c": self.company})
    return [dict(row) for row in rows.mappings()]

  async def card(self) -> dict[str, Any]:
    row = await self.session.execute(text("SELECT bankgiro, plusgiro, iban, bic FROM suppliers WHERE id = CAST(:s AS uuid)"), {"s": self.supplier_id})
    return dict(row.mappings().one())


@pytest_asyncio.fixture
async def world(session: AsyncSession) -> World:
  return World(session, await seed_company(session))


class Registration:
  """createSupplierInvoiceRegistrationEntry, mocked: answers `entry` and records the row, the lines and the posting context."""

  def __init__(self, entry: dict[str, Any] | None) -> None:
    self.entry = entry
    self.calls: list[tuple[Any, ...]] = []

  async def __call__(self, _session: Any, _company: Any, _user: Any, *args: Any) -> Any:
    self.calls.append(args)
    return self.entry


@pytest.fixture
def registration(monkeypatch: pytest.MonkeyPatch) -> Registration:
  fake = Registration(None)
  monkeypatch.setattr(supplier_invoice_entries, "create_supplier_invoice_registration_entry", fake)
  return fake


def refused(outcome: OperationOutcome) -> str | None:
  assert outcome.ok is False, outcome
  return outcome.code


DEFERS = {"defer_invoice_booking": True}


@pytest.mark.asyncio
class TestTheSuppliersDefaultDimensions:
  async def test_registers_the_invoice_with_the_suppliers_default_when_the_request_names_none(self, world: World) -> None:
    await world.set_up(supplier={"default_dimensions": {"1": "FAST01"}})
    assert (await world.preview()).preview["default_dimensions"] == {"1": "FAST01"}

  async def test_keeps_a_bag_the_request_sends_empty_included(self, world: World) -> None:
    await world.set_up(supplier={"default_dimensions": {"1": "FAST01"}})
    assert (await world.preview(default_dimensions={"6": "P001"})).preview["default_dimensions"] == {"6": "P001"}
    assert (await world.preview(default_dimensions={})).preview["default_dimensions"] == {}


SELF_BILL_LINES = [
  {"description": "Flexintäkt", "amount": 17564.15, "account_number": "4010", "vat_rate": 0.25},
  {"description": "Handelsavgift", "amount": -2107.7, "account_number": "4010", "vat_rate": 0.25},
]


@pytest.mark.asyncio
class TestVatAsTheDocumentStatesIt:
  """crm#1367."""

  async def test_books_the_vat_on_the_summed_base_per_rate_not_line_by_line(self, world: World) -> None:
    await world.set_up(settings=DEFERS)
    preview = (await world.preview(items=SELF_BILL_LINES)).preview
    assert [float(preview[k]) for k in ("subtotal", "vat_amount", "total")] == [15456.45, 3864.11, 19320.56]
    assert [float(line["vat_amount"]) for line in preview["items"]] == [4391.04, -526.93]
    assert preview["vat_by_rate"] == [{"rate": 0.25, "base": 15456.45, "vat": 3864.11, "source": "computed"}]

  async def test_books_the_stated_vat_breakdown_within_the_per_line_rounding(self, world: World) -> None:
    await world.set_up(settings=DEFERS)
    preview = (await world.preview(items=SELF_BILL_LINES, vat_breakdown=[{"vat_rate": 0.25, "vat_amount": 3864.12}])).preview
    assert [float(preview[k]) for k in ("vat_amount", "total")] == [3864.12, 19320.57]

  async def test_refuses_a_vat_breakdown_the_lines_cannot_carry(self, world: World) -> None:
    await world.set_up(settings=DEFERS)
    outcome = await world.preview(items=SELF_BILL_LINES, vat_breakdown=[{"vat_rate": 0.12, "vat_amount": 10}])
    assert refused(outcome) == "VAT_BREAKDOWN_MISMATCH"
    assert outcome.details["reason"] == "rate_not_on_lines"

  async def test_keeps_a_lines_own_vat_amount_instead_of_dropping_it(self, world: World) -> None:
    await world.set_up(settings=DEFERS)
    line = {"description": "Bil", "amount": 1000, "account_number": "5611", "vat_rate": 0.25, "vat_amount": 125}
    preview = (await world.preview(items=[line])).preview
    assert [preview["items"][0]["vat_amount"], preview["vat_amount"], preview["total"]] == [125, 125, 1125]

  async def test_stores_a_lines_explicit_vat_amount_of_0_at_rate_0(self, world: World) -> None:
    """#3571: a stored 0 reads as "nothing stored" at booking."""
    await world.set_up(settings=DEFERS)
    line = {"description": "Test", "amount": 1000, "account_number": "5010", "vat_rate": 0.25, "vat_amount": 0}
    preview = (await world.preview(items=[line])).preview
    assert (preview["items"][0]["vat_rate"], preview["items"][0]["vat_amount"]) == (0, 0)
    assert (preview["vat_amount"], preview["total"]) == (0, 1000)

  async def test_a_company_without_avdragsratt_folds_the_vat_the_document_states_into_the_cost(self, world: World) -> None:
    """Python-only: the fold runs after the document's VAT is spread."""
    await world.set_up(settings={**DEFERS, "vat_registered": False})
    line = {"description": "Bil", "amount": 1000, "account_number": "5611", "vat_rate": 0.25, "vat_amount": 125}
    preview = (await world.preview(items=[line])).preview
    assert (preview["items"][0]["line_total"], preview["vat_amount"], preview["total"]) == (1125, 0, 1125)
    assert preview["vat_registration"]["seller_vat_added_to_cost"] == 125


NO_CARD = {"bankgiro": None, "plusgiro": None, "iban": None, "bic": None}


@pytest.mark.asyncio
class TestTheAccountTheDocumentStates:
  async def set_up(self, world: World, bankgiro: str | None) -> None:
    # Kontantmetoden: no registration verifikat, so the test stays on the payee.
    extracted = {"extracted_data": {"supplier": {"name": "Derome Bygg AB", "bankgiro": "9020-0007"}}}
    await world.set_up(supplier={"bankgiro": bankgiro}, item=extracted, settings={"accounting_method": "cash"})

  async def test_keeps_a_changed_account_on_the_invoice_leaves_the_card_alone_and_says_why_the_payment_waits(self, world: World) -> None:
    await self.set_up(world, "5050-1055")
    outcome = await world.convert()
    assert [w["code"] for w in outcome.warnings or []] == ["SUPPLIER_PAYEE_CHANGED"]
    [invoice] = await world.invoices()
    assert (invoice["payee_bankgiro"], invoice["payee_plusgiro"], invoice["payee_iban"]) == ("9020-0007", None, None)
    assert await world.card() == {**NO_CARD, "bankgiro": "5050-1055"}

  async def test_fills_a_card_that_has_no_account_for_a_supplier_never_paid_without_a_warning(self, world: World) -> None:
    await self.set_up(world, None)
    outcome = await world.convert()
    assert (outcome.ok, outcome.warnings) == (True, None)
    assert [i["payee_bankgiro"] for i in await world.invoices()] == ["9020-0007"]
    assert await world.card() == {**NO_CARD, "bankgiro": "9020-0007"}

  async def test_a_refused_conversion_leaves_the_card_as_it_was(self, world: World) -> None:
    await self.set_up(world, None)
    first, second = world.item_id, await world._insert("invoice_inbox_items", {"status": "received", "source": "upload"})
    world.item_id = second
    assert (await world.convert()).ok
    world.item_id = first
    assert refused(await world.convert()) == "SI_CREATE_DUPLICATE_INVOICE_NUMBER"
    assert await world.card() == NO_CARD

  async def test_touches_nothing_on_a_dry_run(self, world: World) -> None:
    await self.set_up(world, "5050-1055")
    assert (await world.convert(dry_run=True)).dry_run is True
    assert await world.card() == {**NO_CARD, "bankgiro": "5050-1055"}
    assert await world.invoices() == []


@pytest.mark.asyncio
class TestReverseChargeFollowsCreateSupplierInvoice:
  async def preview(self, world: World, supplier_type: str, line: dict[str, Any] | None = None, **overrides: Any) -> OperationOutcome:
    await world.set_up(supplier={"supplier_type": supplier_type}, settings=DEFERS)
    return await world.preview(items=[{"description": "Cloud hosting", "amount": 10000, "account_number": "6540", **(line or {})}], **overrides)

  async def test_reverse_charge_true_treatment_reverse_charge_line_rate_0_payable_net(self, world: World) -> None:
    preview = (await self.preview(world, "eu_business", reverse_charge=True)).preview
    assert (preview["vat_treatment"], preview["reverse_charge"]) == ("reverse_charge", True)
    assert [preview[k] for k in ("subtotal", "vat_amount", "total", "total_sek")] == [10000, 0, 10000, 10000]
    assert preview["items"][0]["vat_rate"] == 0

  async def test_reverse_charge_true_with_a_non_zero_line_rate_is_refused_like_post_supplier_invoices(self, world: World) -> None:
    outcome = await self.preview(world, "eu_business", {"vat_rate": 0.25}, reverse_charge=True)
    assert refused(outcome) == "VALIDATION_ERROR"
    assert (outcome.details["field"], outcome.details["reverse_charge"]) == ("items[0].vat_rate", True)

  async def test_a_line_on_the_import_basis_4545_is_refused(self, world: World) -> None:
    outcome = await self.preview(world, "non_eu_business", {"account_number": "4545"}, reverse_charge=True)
    assert refused(outcome) == "SI_REVERSE_CHARGE_ACCOUNT"
    assert outcome.details == {"field": "items[0].account_number", "account_number": "4545", "reason": "other_box", "account_box": "ruta50"}

  async def test_a_line_on_a_cost_account_whose_momskod_is_trepartshandel_is_refused_by_the_company_momskoder(
    self, world: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def chart(*_: Any) -> dict[str, Any]:
      return {"4020": {"default_vat_treatment": "triangulation_eu_goods", "default_vat_rate": None}}

    monkeypatch.setattr(chart_vat_treatments, "fetch_chart_vat_treatments", chart)
    outcome = await self.preview(world, "eu_business", {"account_number": "4020"}, reverse_charge=True)
    assert refused(outcome) == "SI_REVERSE_CHARGE_ACCOUNT"
    assert (outcome.details["reason"], outcome.details["account_box"]) == ("other_box", "ruta37")

  async def test_a_foreign_supplier_without_the_flag_defaults_to_reverse_charge(self, world: World) -> None:
    preview = (await self.preview(world, "non_eu_business")).preview
    assert [preview[k] for k in ("vat_treatment", "reverse_charge", "vat_amount", "total")] == ["reverse_charge", True, 0, 10000]

  async def test_an_explicit_reverse_charge_false_on_a_foreign_supplier_is_kept(self, world: World) -> None:
    preview = (await self.preview(world, "eu_business", {"vat_rate": 0}, reverse_charge=False, vat_treatment="exempt")).preview
    assert [preview[k] for k in ("vat_treatment", "reverse_charge", "total")] == ["exempt", False, 10000]

  async def test_a_swedish_supplier_without_the_flag_keeps_the_25_percent_default(self, world: World) -> None:
    preview = (await self.preview(world, "swedish_business")).preview
    assert [preview[k] for k in ("vat_treatment", "reverse_charge", "vat_amount", "total")] == ["standard_25", False, 2500, 12500]

  async def test_periodisering_on_a_foreign_supplier_without_the_flag_is_refused(self, world: World) -> None:
    outcome = await self.preview(world, "eu_business", {"accrual_period_start": "2026-09-01", "accrual_period_end": "2027-08-31"})
    assert refused(outcome) == "SI_CREATE_ACCRUAL_REVERSE_CHARGE"

  async def test_the_commit_stores_reverse_charge_the_treatment_the_kind_and_remaining_amount_net(self, world: World) -> None:
    await world.set_up(supplier={"supplier_type": "eu_business"}, settings=DEFERS)
    line = {"description": "Varor", "amount": 10000, "account_number": "4010"}
    assert (await world.convert(world.body(items=[line], reverse_charge_kind="eu_goods"))).ok
    [invoice] = await world.invoices()
    assert [invoice[k] for k in ("vat_treatment", "reverse_charge", "reverse_charge_kind")] == ["reverse_charge", True, "eu_goods"]
    assert [invoice[k] for k in ("subtotal", "vat_amount", "total", "remaining_amount")] == [10000, 0, 10000, 10000]

  async def test_goods_or_services_is_only_a_choice_on_an_eu_reverse_charge_invoice(self, world: World) -> None:
    """Python-only: resolveSupplierInvoiceReverseChargeKind, through this door."""
    swedish = await self.preview(world, "swedish_business", reverse_charge_kind="eu_goods")
    assert (refused(swedish), swedish.details["reason"]) == ("SI_CREATE_INVALID_INPUT", "reverse_charge_kind_without_reverse_charge")
    outside = await self.preview(world, "non_eu_business", reverse_charge_kind="eu_services")
    assert (refused(outside), outside.details["reason"]) == ("SI_CREATE_INVALID_INPUT", "reverse_charge_kind_not_eu_supplier")
    assert (await self.preview(world, "eu_business", reverse_charge_kind="eu_services")).preview["reverse_charge_kind"] == "eu_services"


@pytest.fixture
def _unported_owners(monkeypatch: pytest.MonkeyPatch) -> None:
  credited_underlag.install_owner_fakes(monkeypatch)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_unported_owners")
class TestAnItemWhoseSupplierInvoiceWasCredited:
  """inbox-convert-registers-again.test.ts, on a real registration and a real kreditfaktura. Its reversed kreditfaktura and
  its invoice that still stands are test_pg_credited_underlag_registers_again.py's."""

  async def credited(self, session: AsyncSession) -> tuple[credited_underlag.Seed, credited_underlag.Credited]:
    s = await credited_underlag.seed(session)
    return s, await credited_underlag.registered_on_the_wrong_supplier_and_credited(session, s)

  async def pointer(self, session: AsyncSession, item: UUID) -> str:
    return str(await scalar(session, "SELECT created_supplier_invoice_id FROM invoice_inbox_items WHERE id = :id", id=item))

  async def test_is_registered_again_the_new_verifikat_gets_a_copy_and_the_item_names_the_new_invoice(self, session: AsyncSession) -> None:
    s, credited = await self.credited(session)
    outcome = await credited_underlag.convert(session, s, credited.item, s.right)
    assert (outcome.ok, outcome.warnings) == (True, None), outcome
    registered = await credited_underlag.invoice_row(session, outcome.data["invoice"]["id"])
    await credited_underlag.holds_its_own_copy(session, registered, credited)
    assert await self.pointer(session, credited.item) == outcome.data["invoice"]["id"]

  async def test_a_copy_that_cannot_be_made_leaves_the_registration_standing_and_says_so(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s, credited = await self.credited(session)

    async def fails(*_: Any, **__: Any) -> Any:
      raise RuntimeError("document copy: the source file failed its integrity check")

    monkeypatch.setattr(link_document, "link_document_copy_to_voucher", fails)
    outcome = await credited_underlag.convert(session, s, credited.item, s.right)
    assert [w["code"] for w in outcome.warnings or []] == ["DOCUMENT_LINK_FAILED"]
    registered = await credited_underlag.invoice_row(session, outcome.data["invoice"]["id"])
    assert registered["document_id"] == credited.document_id
    assert await self.pointer(session, credited.item) == outcome.data["invoice"]["id"]

  async def test_a_company_that_books_later_gets_a_copy_on_no_verifikat_yet_for_the_booking_to_anchor(self, session: AsyncSession) -> None:
    s, credited = await self.credited(session)
    await session.execute(text("UPDATE company_settings SET defer_invoice_booking = true WHERE company_id = :c"), {"c": s.company_id})
    outcome = await credited_underlag.convert(session, s, credited.item, s.right)
    assert outcome.data["registration_journal_entry_id"] is None
    registered = await credited_underlag.invoice_row(session, outcome.data["invoice"]["id"])
    assert registered["document_id"] != credited.document_id
    assert (await credited_underlag.document_row(session, registered["document_id"]))["journal_entry_id"] is None

  async def test_the_dry_run_says_it_registers_the_underlag_again_with_a_copy_and_writes_nothing(self, session: AsyncSession) -> None:
    s, credited = await self.credited(session)
    context = OperationContext(session=session, company_id=s.company_id, user_id=s.user_id, log=credited_underlag.log)
    body = CreateSupplierInvoiceSchema.model_validate(credited_underlag.body(s.right))
    outcome = await convert_inbox_item_to_supplier_invoice(context, str(credited.item), body, dry_run=True)
    assert outcome.preview["registers_again"] == {"released_supplier_invoice_id": credited.wrong_invoice, "copies_document": True}
    assert await scalar(session, "SELECT count(*) FROM supplier_invoices WHERE supplier_id = :s", s=s.right) == 0
    assert await self.pointer(session, credited.item) == credited.wrong_invoice


def staged(**overrides: Any) -> dict[str, Any]:
  line = {"line_number": 1, "description": "Rad", "quantity": 2, "unit": "tim", "unit_price": 500, "line_total": 1000, "account_number": "6530"}
  return {
    "inbox_item_id": "item-1",
    "supplier_id": "supplier-1",
    "supplier_invoice_number": "F-1",
    "invoice_date": "2026-05-15",
    "due_date": "2026-06-14",
    "currency": "SEK",
    "exchange_rate": None,
    "vat_treatment": "standard_25",
    "subtotal": 1000,
    "vat_amount": 250,
    "total": 1250,
    "notes": None,
    "items": [{**line, "vat_rate": 0.25, "vat_amount": 250}],
    **overrides,
  }


def staged_body(**overrides: Any) -> CreateSupplierInvoiceSchema:
  result = staged_conversion(staged(**overrides))
  assert result.ok and result.body is not None, result
  return result.body


class TestStagedConversion:
  def test_keeps_a_line_as_it_was_staged_quantity_and_price_when_they_make_its_amount_its_own_vat(self) -> None:
    [line] = staged_body().items
    assert (line.quantity, line.unit, line.unit_price, line.vat_rate, line.vat_amount) == (2, "tim", 500, 0.25, 250)
    assert line.amount is None

  def test_takes_the_amount_when_quantity_and_price_do_not_make_it(self) -> None:
    raw = {"description": "Rad", "quantity": 1, "unit_price": 0, "line_total": 1000, "account_number": "6530", "vat_rate": 0.25, "vat_amount": 250}
    [line] = staged_body(items=[raw]).items
    assert (line.amount, line.unit_price) == (1000, None)

  def test_carries_the_header_total_for_the_approval_to_hold_the_lines_to(self) -> None:
    result = staged_conversion(staged())
    assert (result.ok, result.inbox_item_id, result.approved_total) == (True, "item-1", 1250)

  def test_no_notes_staged_is_no_notes_given(self) -> None:
    assert [staged_body(notes=notes).notes for notes in (None, "", "Avtal 12")] == [None, "", "Avtal 12"]

  def test_no_dimensions_staged_stays_none(self) -> None:
    """An omitted bag would take the supplier's default the approver never saw."""
    assert staged_body().default_dimensions == {}
    assert staged_body(default_dimensions={"1": "KS01"}).default_dimensions == {"1": "KS01"}

  def test_snaps_a_percent_shaped_rate_from_an_old_op(self) -> None:
    line = {"description": "Rad", "line_total": 1000, "account_number": "6530", "vat_rate": 25, "vat_amount": 250}
    assert staged_body(items=[line]).items[0].vat_rate == 0.25

  @pytest.mark.parametrize("treatment", ["reverse_charge", "exempt", "export"])
  def test_a_treatment_without_seller_vat_carries_none_whatever_an_old_op_still_says(self, treatment: str) -> None:
    [line] = staged_body(vat_treatment=treatment).items
    assert (line.vat_rate, line.vat_amount) == (0, 0)

  def test_the_flag_follows_the_staged_treatment_an_op_without_one_gets_the_suppliers_default(self) -> None:
    assert staged_body(vat_treatment="reverse_charge").reverse_charge is True
    assert staged_body().reverse_charge is False
    assert staged_body(vat_treatment=None).reverse_charge is None

  @pytest.mark.parametrize(
    ("overrides", "code"),
    [
      pytest.param({"supplier_invoice_number": "  "}, "SI_CREATE_INVALID_INPUT", id="a missing number"),
      pytest.param({"items": []}, "SI_CREATE_INVALID_INPUT", id="no lines"),
      pytest.param({"due_date": None}, "SI_CREATE_INVALID_INPUT", id="no due date"),
      pytest.param({"items": [{"description": "Rad", "line_total": 1000}]}, "SI_CREATE_ITEM_ACCOUNT_MISSING", id="a line with no account"),
      pytest.param({"reverse_charge_kind": "eu_nonsense"}, "SI_CREATE_INVALID_INPUT", id="a kind no supplier has"),
    ],
  )
  def test_refuses_what_cannot_be_an_invoice(self, overrides: dict[str, Any], code: str) -> None:
    result = staged_conversion(staged(**overrides))
    assert (result.ok, result.code) == (False, code)

  @pytest.mark.parametrize(("overrides", "message"), [({"total": "x"}, "finite"), ({"exchange_rate": "x"}, "exchange_rate")])
  def test_refuses_a_number_that_is_none(self, overrides: dict[str, Any], message: str) -> None:
    result = staged_conversion(staged(**overrides))
    assert result.ok is False
    assert message in (result.error or "")


@pytest.mark.asyncio
class TestAnApprovalAndABookedItem:
  async def booked(self, world: World, where: str, settings: dict[str, Any] | None = None) -> str:
    """The item on a live verifikat: its own stamp, or its document on it."""
    entry = await insert_posted_journal_entry(world.session, world.seeded, voucher_number=1)
    document = await insert_document(world.session, world.seeded, entry if where == "document" else None)
    await world.set_up(item={"document_id": document, **({"created_journal_entry_id": entry} if where == "stamp" else {})}, settings=settings)
    return str(entry)

  async def test_an_approved_total_the_lines_do_not_reach_stops_before_an_ankomstnummer_is_drawn(self, world: World) -> None:
    await world.set_up()
    outcome = await world.convert(approved_total=2000)
    assert refused(outcome) == "SI_CREATE_TOTALS_MISMATCH"
    assert outcome.message_sv is not None and outcome.message_sv.endswith("Raderna inklusive moms: 1250, totalbelopp: 2000.")
    assert await world.invoices() == []

  @pytest.mark.parametrize(("approved", "amount"), [(-1250, 1000), (None, -1000)], ids=["an approved total", "lines"])
  async def test_below_zero_is_a_credit_note_never_a_payable_of_its_own(self, world: World, approved: int | None, amount: int) -> None:
    await world.set_up(settings={"accounting_method": "cash"})
    body = world.body(items=[{"description": "Rad", "amount": amount, "account_number": "6530", "vat_rate": 0.25}])
    assert refused(await world.convert(body, approved_total=approved)) == "INBOX_ITEM_IS_CREDIT_NOTE"
    assert await world.invoices() == []

  async def test_rounding_passes_and_the_payable_stays_what_2440_is_credited(self, world: World) -> None:
    await world.set_up(settings={"accounting_method": "cash"})
    assert (await world.convert(approved_total=1250.4)).ok
    assert [i["total"] for i in await world.invoices()] == [1250]

  @pytest.mark.parametrize("where", ["stamp", "document"])
  async def test_a_live_verifikat_refuses_a_registration_verifikat_on_a_dry_run_too(self, world: World, where: str) -> None:
    entry = await self.booked(world, where)
    outcome = await world.convert()
    assert (refused(outcome), outcome.details) == ("INBOX_ITEM_ALREADY_BOOKED", {"inbox_item_id": world.item_id, "journal_entry_id": entry})
    assert refused(await world.convert(dry_run=True)) == "INBOX_ITEM_ALREADY_BOOKED"
    assert await world.invoices() == []

  @pytest.mark.parametrize("settings", [{"accounting_method": "cash"}, DEFERS], ids=["kontantmetoden", "a company that defers booking"])
  async def test_registers_with_no_verifikat_which_books_nothing_twice(self, world: World, settings: dict[str, Any]) -> None:
    await self.booked(world, "document", settings)
    assert (await world.convert()).ok
    assert len(await world.invoices()) == 1

  async def test_a_reversed_verifikat_on_its_document_books_nothing_the_conversion_goes_through(self, world: World) -> None:
    entry = await self.booked(world, "document", {"accounting_method": "cash"})
    await world.session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = CAST(:id AS uuid)"), {"id": entry})
    assert (await world.convert()).ok


@pytest.mark.asyncio
class TestTheDryRunWithItsVerifikat:
  async def set_up(self, world: World, **settings: Any) -> CreateSupplierInvoiceSchema:
    """An EU supplier's services in euro: the rate and the reverse charge are what a header built apart from the row could
    get wrong."""
    await world.set_up(supplier={"name": "Cloudhost GmbH", "supplier_type": "eu_business"}, settings=settings)
    line = {"description": "Hosting", "amount": 1000, "account_number": "6540", "vat_rate": 0}
    return world.body(currency="EUR", exchange_rate=11.4321, reverse_charge=True, items=[line])

  @pytest.fixture
  def built(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """The real builder, its arguments recorded."""
    calls: list[tuple[Any, ...]] = []
    build = supplier_invoice_entries.build_supplier_invoice_registration_entry_input

    async def record(session: Any, company_id: Any, *args: Any) -> Any:
      calls.append(args)
      return await build(session, company_id, *args)

    monkeypatch.setattr(supplier_invoice_entries, "build_supplier_invoice_registration_entry_input", record)
    return calls

  async def test_without_with_verifikat_it_answers_as_before_no_verifikat_none_built(self, world: World, built: list[Any]) -> None:
    outcome = await world.convert(await self.set_up(world), dry_run=True)
    assert outcome.dry_run is True
    assert "verifikat" not in outcome.preview
    assert built == []

  async def test_builds_over_the_row_the_commit_inserts_and_the_lines_the_commit_books_and_states_the_rows(
    self, world: World, built: list[Any], registration: Registration
  ) -> None:
    body = await self.set_up(world)
    verifikat = (await world.convert(body, dry_run=True, with_verifikat=True)).preview["verifikat"]
    assert verifikat["entry_date"] == "2026-05-15"
    sides = {line["account_number"]: (float(line["debit_amount"]), float(line["credit_amount"])) for line in verifikat["lines"]}
    assert (sides["6540"], sides["2440"]) == ((11432.1, 0), (0, 11432.1))
    assert verifikat["total_debit"] == verifikat["total_credit"]
    [(header, items, supplier_type, supplier_name)] = built

    registration.entry = {"id": str(uuid4())}
    outcome = await world.convert(body)
    [(registered, booked, booked_type, booked_name, posting)] = registration.calls
    assert (header["id"], header["arrival_number"], header["is_self_billed"]) == ("", None, False)
    assert registered["id"] == str((await world.invoices())[0]["id"])
    numeric = {key: float(value) for key, value in header.items() if hasattr(value, "as_tuple")}
    row = {key: value for key, value in {**header, **numeric}.items() if key not in ("id", "arrival_number")}
    assert {key: registered[key] for key in row} == row
    assert [row[k] for k in ("currency", "exchange_rate", "reverse_charge", "vat_treatment")] == ["EUR", 11.4321, True, "reverse_charge"]
    assert items == booked
    assert (supplier_type, supplier_name) == (booked_type, booked_name)
    # Python-only: the posting port is told the inbox item and that a person registered it.
    assert (posting()["inbox_item_id"], posting()["link_basis"]["link_basis"]) == (world.item_id, "user_created")
    assert outcome.data["registration_journal_entry_id"] == registration.entry["id"]

  async def test_a_company_that_defers_booking_no_verifikat_now_and_none_built(self, world: World, built: list[Any]) -> None:
    outcome = await world.convert(await self.set_up(world, **DEFERS), dry_run=True, with_verifikat=True)
    assert outcome.preview["verifikat"] is None
    assert built == []

  async def test_no_open_fiscal_year_for_the_date_the_commits_refusal_and_nothing_written(self, world: World) -> None:
    await self.set_up(world)
    line = {"description": "Hosting", "amount": 1000, "account_number": "6540"}
    body = world.body(invoice_date="2019-05-15", due_date="2019-06-14", reverse_charge=True, items=[line])
    assert refused(await world.convert(body, dry_run=True, with_verifikat=True)) == "SI_CREATE_NO_FISCAL_PERIOD"
    assert refused(await world.convert(body)) == "SI_CREATE_NO_FISCAL_PERIOD"
    assert await world.invoices() == []


@pytest.mark.asyncio
async def test_a_self_billing_invoice_is_never_converted_from_an_underlag(world: World) -> None:
  """Python-only: crm#1367, refused before the item is read."""
  await world.set_up()
  body = CreateSupplierInvoiceSchema.model_construct(supplier_id=world.supplier_id, is_self_billed=True, items=[])
  outcome = await world.convert(body)
  assert (refused(outcome), outcome.details) == ("SI_SELF_BILL_UNSUPPORTED", {"reason": "inbox_item_id"})
