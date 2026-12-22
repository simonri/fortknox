"""Ports of the supplier register's lib tests, with real Postgres in place of the table mock:

- src/lib/suppliers/__tests__/create-supplier.test.ts (13 of 14 cases)
- src/lib/suppliers/__tests__/update-supplier.test.ts (16 of 19 cases)
- src/lib/suppliers/__tests__/default-dimensions.test.ts (8 of 10 cases)
- src/lib/suppliers/__tests__/archive-supplier.test.ts (7 of 7 cases)

Dropped: the six cases of tolerateMissingDefaultDimensions, the retry for a database that does not have
suppliers.default_dimensions yet. Migrations run before the API starts here, so the retry is not ported.
"""

from dataclasses import replace
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.vat_entries import generate_reverse_charge_purchase_lines, reverse_charge_kind_for_supplier_type
from api.common.api_schemas.parties import CreateSupplierSchema, UpdateSupplierSchema
from api.common.zod import parse, safe_parse, zod_output
from api.events.bus import event_bus
from api.models.user import User
from api.suppliers.archive import OPEN_SUPPLIER_INVOICE_STATUSES, archive_supplier
from api.suppliers.commands import SUPPLIER_COLUMNS, create_supplier, update_supplier
from api.suppliers.default_dimensions import invoice_default_dimensions, refuse_unknown_supplier_dimensions, supplier_default_dimensions
from api.suppliers.record import SUPPLIER_RECORD_KEYS, SupplierRecordSchema, read_supplier_record
from api.tests.ledger.conftest import insert_dimension, insert_dimension_value
from api.tests.parties.conftest import insert_supplier, refuse, row
from api.tests.parties.test_supplier_and_export_routes import supplier_invoice
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def create_input(**fields: Any) -> dict[str, Any]:
  return zod_output(parse(CreateSupplierSchema, {"name": "Testbrand AB", **fields}))


def update_input(**fields: Any) -> dict[str, Any]:
  return zod_output(parse(UpdateSupplierSchema, fields))


def refusal(**fields: Any) -> str:
  parsed = safe_parse(CreateSupplierSchema, {"name": "Testbrand AB", **fields})
  assert not parsed.success
  return str(parsed.error)


@pytest.fixture
def ctx(session: AsyncSession, company: UUID, user: User) -> OperationContext:
  return OperationContext(session=session, company_id=company, user_id=user.id, log=structlog.get_logger("test"))


async def supplier_count(session: AsyncSession, company: UUID) -> int:
  return (await session.execute(text("SELECT count(*) FROM suppliers WHERE company_id = :c"), {"c": company})).scalar_one()


async def enable_dimensions(session: AsyncSession, company: UUID) -> None:
  await session.execute(text("UPDATE company_settings SET dimensions_enabled = true WHERE company_id = :c"), {"c": company})


async def archived_property_code(session: AsyncSession, company: UUID) -> None:
  """A company with dimensions on whose code FAST01 of dimension 1 is archived."""
  await enable_dimensions(session, company)
  dimension = await insert_dimension(session, company, 1, "Fastighet")
  await insert_dimension_value(session, company, dimension, "FAST01", is_active=False)


class TestCreateSupplierSchema:
  """The register rules every door applies."""

  def test_stores_the_10_digit_key_for_every_accepted_spelling_of_a_swedish_org_number(self) -> None:
    for typed in ("556677-8899", "5566778899", "165566778899", " 556677-8899 "):
      assert create_input(org_number=typed)["org_number"] == "5566778899", typed

  def test_keeps_a_foreign_suppliers_home_registry_number_as_sent(self) -> None:
    assert create_input(supplier_type="eu_business", org_number="DK12345678")["org_number"] == "DK12345678"

  def test_accepts_an_eu_supplier_with_no_vat_number(self) -> None:
    assert "vat_number" not in create_input(name="Kleinanbieter GmbH", supplier_type="eu_business", country="DE")

  def test_refuses_a_bankgiro_whose_luhn_check_digit_is_wrong_and_accepts_a_valid_one(self) -> None:
    assert "Bankgiro" in refusal(bankgiro="123-4568")
    assert create_input(bankgiro="5050-1055")["bankgiro"] == "5050-1055"

  @pytest.mark.parametrize(("field", "value", "message"), [("plusgiro", "abc", "Plusgiro"), ("iban", "SE12", "IBAN"), ("bic", "NOTABIC!", "BIC")])
  def test_refuses_a_payment_field_that_cannot_route_a_payment(self, field: str, value: str, message: str) -> None:
    assert message in refusal(**{field: value})

  def test_lets_an_empty_payment_field_through(self) -> None:
    assert create_input(bankgiro="", iban="  ")["bankgiro"] == ""

  def test_needs_no_supplier_type_the_service_defaults_it(self) -> None:
    assert "supplier_type" not in create_input()


def test_books_eu_service_purchase_basis_lines_from_supplier_type_alone() -> None:
  """Omvänd betalningsskyldighet on an EU purchase follows supplier_type, never the supplier's VAT number."""
  parsed = create_input(name="Kleinanbieter GmbH", supplier_type="eu_business")
  lines = generate_reverse_charge_purchase_lines(base=1000, kind=reverse_charge_kind_for_supplier_type(parsed["supplier_type"]))
  assert [line["account_number"] for line in lines] == ["2645", "2614", "4535", "4598"]


@pytest.mark.asyncio
class TestCreateSupplier:
  async def test_inserts_the_register_defaults_the_clearing_and_account_number_included(
    self, session: AsyncSession, company: UUID, user: User, ctx: OperationContext, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    emitted: list[Any] = []

    async def emit(event: Any, *, session: AsyncSession | None) -> None:
      emitted.append(event)

    monkeypatch.setattr(event_bus, "emit", emit)
    outcome = await create_supplier(ctx, create_input(clearing_number="8327", account_number="9123456", bankgiro="", email=""))

    assert outcome.ok and outcome.created
    assert tuple(outcome.data) == SUPPLIER_COLUMNS
    stored = await row(session, "suppliers", outcome.data["id"])
    assert {
      "user_id": user.id,
      "company_id": company,
      "supplier_type": "swedish_business",
      "country": "SE",
      "default_payment_terms": 30,
      "default_currency": "SEK",
      "clearing_number": "8327",
      "account_number": "9123456",
      # An empty field is "not set": null, never ''.
      "bankgiro": None,
      "email": None,
      "auto_debit": False,
      "default_dimensions": {},
    }.items() <= stored.items()
    [created] = emitted
    assert created.type == "supplier.created"
    assert (created.payload.supplier["id"], created.payload.supplier["company_id"]) == (outcome.data["id"], str(company))

  async def test_answers_a_duplicate_org_number_with_its_code_and_does_not_echo_the_number(self, session: AsyncSession, ctx: OperationContext) -> None:
    # suppliers has no unique index on org_number: the TS queued the 23505 too.
    await refuse(session, "suppliers", errcode="23505")
    outcome = await create_supplier(ctx, create_input(org_number="556677-8899"))
    assert (outcome.ok, outcome.code, outcome.details) == (False, "SUPPLIER_DUPLICATE_ORG_NUMBER", {"field": "org_number"})

  async def test_stores_a_default_dimension_bag_only_when_it_has_codes(self, session: AsyncSession, ctx: OperationContext) -> None:
    tagged = await create_supplier(ctx, create_input(default_dimensions={"1": " FAST01 "}))
    assert (await row(session, "suppliers", tagged.data["id"]))["default_dimensions"] == {"1": "FAST01"}
    untagged = await create_supplier(ctx, create_input(default_dimensions={}), dry_run=True)
    assert untagged.preview["default_dimensions"] == {}

  async def test_refuses_a_default_the_registry_does_not_have_on_the_dry_run_too_before_anything_is_written(
    self, session: AsyncSession, company: UUID, ctx: OperationContext
  ) -> None:
    await enable_dimensions(session, company)
    for dry_run in (True, False):
      outcome = await create_supplier(ctx, create_input(default_dimensions={"9": "X1"}), dry_run=dry_run)
      assert (outcome.ok, outcome.code) == (False, "DIMENSION_VALIDATION_FAILED")
      [issue] = outcome.details["issues"]
      assert (issue["sie_dim_no"], issue["reason"]) == ("9", "unknown_dimension")
    assert await supplier_count(session, company) == 0

  async def test_previews_the_row_on_a_dry_run_and_writes_nothing(self, session: AsyncSession, company: UUID, ctx: OperationContext) -> None:
    outcome = await create_supplier(ctx, create_input(default_payment_terms=0), dry_run=True)
    assert outcome.ok and outcome.dry_run
    assert (outcome.preview["name"], outcome.preview["default_payment_terms"]) == ("Testbrand AB", 0)
    assert await supplier_count(session, company) == 0


STORED = {"name": "Elnät AB", "org_number": "5560000000", "bankgiro": "123-4567"}


@pytest.mark.asyncio
class TestUpdateSupplier:
  @pytest_asyncio.fixture
  async def supplier(self, session: AsyncSession, company: UUID, user: User) -> UUID:
    return await insert_supplier(session, company, user.id, **STORED)

  async def archive(self, session: AsyncSession, supplier: UUID) -> None:
    await session.execute(text("UPDATE suppliers SET archived_at = '2026-05-01T00:00:00Z', is_active = false WHERE id = :id"), {"id": supplier})

  async def test_answers_supplier_not_found_for_an_id_that_is_not_a_uuid(self, ctx: OperationContext) -> None:
    assert (await update_supplier(ctx, "sup-1", update_input(city="Lund"))).code == "SUPPLIER_NOT_FOUND"

  async def test_refuses_an_update_that_sends_no_field(self, supplier: UUID, ctx: OperationContext) -> None:
    outcome = await update_supplier(ctx, str(supplier), {})
    assert (outcome.ok, outcome.code, outcome.details["field"]) == (False, "VALIDATION_ERROR", "body")

  async def test_answers_supplier_not_found_when_the_supplier_is_not_in_the_company(self, supplier: UUID, ctx: OperationContext) -> None:
    outsider = replace(ctx, company_id=uuid4())
    assert (await update_supplier(outsider, str(supplier), update_input(city="Lund"))).code == "SUPPLIER_NOT_FOUND"

  async def test_writes_the_fields_sent_the_clearing_and_account_number_included(self, session: AsyncSession, supplier: UUID, ctx: OperationContext) -> None:
    before = await row(session, "suppliers", supplier)
    sent = {"address_line1": "Box 1", "postal_code": "111 22", "city": "Stockholm", "clearing_number": "8327", "account_number": "1234567"}
    outcome = await update_supplier(ctx, str(supplier), update_input(**sent))
    assert outcome.ok and outcome.data["city"] == "Stockholm"
    assert tuple(outcome.data) == SUPPLIER_COLUMNS
    after = await row(session, "suppliers", supplier)
    assert {**after, "updated_at": None} == {**before, **sent, "updated_at": None}

  async def test_previews_only_the_fields_that_change_and_flags_new_payment_details(self, session: AsyncSession, supplier: UUID, ctx: OperationContext) -> None:
    outcome = await update_supplier(ctx, str(supplier), {"name": "Elnät AB", "city": "Lund", "bankgiro": "765-4321"}, dry_run=True)
    assert outcome.ok and outcome.dry_run
    assert outcome.preview["changes"] == {"city": {"from": None, "to": "Lund"}, "bankgiro": {"from": "123-4567", "to": "765-4321"}}
    assert outcome.preview["payment_details_changed"] is True
    assert outcome.preview["city"] == "Lund"
    assert (await row(session, "suppliers", supplier))["bankgiro"] == "123-4567"

  async def test_does_not_flag_payment_details_when_only_contact_fields_change(self, supplier: UUID, ctx: OperationContext) -> None:
    outcome = await update_supplier(ctx, str(supplier), update_input(phone="08-123 45 67"), dry_run=True)
    assert outcome.preview["payment_details_changed"] is False

  async def test_an_archived_supplier_refuses_a_change_to_an_identifying_field(self, session: AsyncSession, supplier: UUID, ctx: OperationContext) -> None:
    await self.archive(session, supplier)
    outcome = await update_supplier(ctx, str(supplier), update_input(name="Nytt namn AB", notes="x"))
    assert (outcome.ok, outcome.code) == (False, "VALIDATION_ERROR")
    assert (outcome.details["field"], outcome.details["offending_fields"]) == ("archived_at", ["name"])
    assert outcome.details["archived_at"].startswith("2026-05-01T00:00:00")
    assert outcome.message_sv and outcome.message_sv.startswith("Leverantören är arkiverad.")
    stored = await row(session, "suppliers", supplier)
    assert (stored["name"], stored["notes"]) == ("Elnät AB", None)

  async def test_an_archived_supplier_takes_a_full_form_echo_whose_identifying_fields_are_unchanged(
    self, session: AsyncSession, supplier: UUID, ctx: OperationContext
  ) -> None:
    await self.archive(session, supplier)
    outcome = await update_supplier(ctx, str(supplier), {"name": "Elnät AB", "address_line1": "", "bankgiro": "123-4567", "notes": "Avslutad"})
    assert outcome.ok and outcome.data["notes"] == "Avslutad"

  async def test_un_archives_with_archived_at_none_and_sets_is_active_back(self, session: AsyncSession, supplier: UUID, ctx: OperationContext) -> None:
    await self.archive(session, supplier)
    assert (await update_supplier(ctx, str(supplier), {"archived_at": None, "name": "Nytt namn AB"})).ok
    stored = await row(session, "suppliers", supplier)
    assert (stored["archived_at"], stored["name"], stored["is_active"]) == (None, "Nytt namn AB", True)

  async def test_carries_a_changed_auto_debit_to_the_suppliers_unpaid_invoices_and_only_then(
    self, session: AsyncSession, company: UUID, user: User, supplier: UUID, ctx: OperationContext
  ) -> None:
    other = await insert_supplier(session, company, user.id, name="Annan AB")
    unpaid = ("registered", "approved", "partially_paid", "overdue")
    for n, status in enumerate((*unpaid, "paid", "disputed"), start=1):
      await supplier_invoice(session, company, user, supplier, n, status=status)
    await supplier_invoice(session, company, user, other, 7, status="registered")

    async def auto_debited() -> set[int]:
      return set((await session.execute(text("SELECT arrival_number FROM supplier_invoices WHERE auto_debit AND company_id = :c"), {"c": company})).scalars())

    # Unchanged (already false) or another field: the invoices are left alone.
    await session.execute(text("UPDATE supplier_invoices SET auto_debit = true WHERE arrival_number = 1 AND company_id = :c"), {"c": company})
    assert (await update_supplier(ctx, str(supplier), update_input(auto_debit=False, city="Lund"))).ok
    assert await auto_debited() == {1}

    outcome = await update_supplier(ctx, str(supplier), update_input(auto_debit=True))
    assert outcome.ok and outcome.data["auto_debit"] is True
    assert await auto_debited() == {1, 2, 3, 4}

  async def test_stores_a_new_default_bag_normalized_after_the_registry_check(self, session: AsyncSession, supplier: UUID, ctx: OperationContext) -> None:
    outcome = await update_supplier(ctx, str(supplier), {"default_dimensions": {"1": " FAST01 "}})
    assert outcome.ok and outcome.data["default_dimensions"] == {"1": "FAST01"}
    assert (await row(session, "suppliers", supplier))["default_dimensions"] == {"1": "FAST01"}

  async def test_refuses_an_archived_code_and_writes_nothing(self, session: AsyncSession, company: UUID, supplier: UUID, ctx: OperationContext) -> None:
    await archived_property_code(session, company)
    outcome = await update_supplier(ctx, str(supplier), update_input(default_dimensions={"1": "FAST01"}, city="Lund"))
    assert (outcome.ok, outcome.code, outcome.details["field"]) == (False, "DIMENSION_VALIDATION_FAILED", "default_dimensions")
    stored = await row(session, "suppliers", supplier)
    assert (stored["default_dimensions"], stored["city"]) == ({}, None)

  async def test_leaves_a_bag_the_form_re_sends_unchanged_alone(self, session: AsyncSession, company: UUID, supplier: UUID, ctx: OperationContext) -> None:
    """No registry check for an archived value already stored."""
    assert (await update_supplier(ctx, str(supplier), update_input(default_dimensions={"1": "FAST01"}))).ok
    await archived_property_code(session, company)
    outcome = await update_supplier(ctx, str(supplier), update_input(phone="08-123", default_dimensions={"1": "FAST01"}))
    assert outcome.ok and outcome.data["phone"] == "08-123"
    only_the_bag = await update_supplier(ctx, str(supplier), update_input(default_dimensions={"1": "FAST01"}))
    assert only_the_bag.ok and only_the_bag.data["default_dimensions"] == {"1": "FAST01"}

  async def test_clears_the_default_with_an_empty_bag_and_previews_the_change(self, session: AsyncSession, supplier: UUID, ctx: OperationContext) -> None:
    assert (await update_supplier(ctx, str(supplier), update_input(default_dimensions={"1": "FAST01"}))).ok
    outcome = await update_supplier(ctx, str(supplier), update_input(default_dimensions={}), dry_run=True)
    assert outcome.preview["changes"] == {"default_dimensions": {"from": {"1": "FAST01"}, "to": {}}}
    assert (await update_supplier(ctx, str(supplier), update_input(default_dimensions={}))).ok
    assert (await row(session, "suppliers", supplier))["default_dimensions"] == {}

  async def test_a_default_bag_stays_editable_on_an_archived_supplier(self, session: AsyncSession, supplier: UUID, ctx: OperationContext) -> None:
    await self.archive(session, supplier)
    assert (await update_supplier(ctx, str(supplier), update_input(default_dimensions={"6": "P001"}))).ok

  async def test_answers_a_duplicate_when_the_org_number_belongs_to_another_supplier(
    self, session: AsyncSession, supplier: UUID, ctx: OperationContext
  ) -> None:
    await refuse(session, "suppliers", errcode="23505")
    outcome = await update_supplier(ctx, str(supplier), {"org_number": "5561111111"})
    assert (outcome.ok, outcome.code, outcome.details) == (False, "SUPPLIER_DUPLICATE_ORG_NUMBER", {"field": "org_number"})


class TestInvoiceDefaultDimensions:
  SUPPLIER: dict[str, Any] = {"default_dimensions": {"1": "FAST01"}}

  def test_takes_the_suppliers_default_when_the_request_sends_none(self) -> None:
    assert invoice_default_dimensions(None, self.SUPPLIER) == {"1": "FAST01"}

  def test_keeps_a_bag_the_request_sends_without_merging_the_default_into_it(self) -> None:
    assert invoice_default_dimensions({"6": "P001"}, self.SUPPLIER) == {"6": "P001"}

  def test_reads_an_empty_bag_sent_with_the_invoice_as_untagged(self) -> None:
    assert invoice_default_dimensions({}, self.SUPPLIER) == {}

  def test_is_empty_for_a_supplier_without_a_default(self) -> None:
    assert invoice_default_dimensions(None, {"default_dimensions": {}}) == {}
    assert invoice_default_dimensions(None, {}) == {}
    assert supplier_default_dimensions(None) == {}

  def test_trims_a_code_and_reads_a_malformed_bag_as_none(self) -> None:
    assert supplier_default_dimensions({"default_dimensions": {"1": " FAST01 "}}) == {"1": "FAST01"}
    assert supplier_default_dimensions({"default_dimensions": {"x": "FAST01"}}) == {}


@pytest.mark.asyncio
class TestRefuseUnknownSupplierDimensions:
  async def test_passes_an_empty_bag(self, session: AsyncSession, company: UUID) -> None:
    await enable_dimensions(session, company)
    assert await refuse_unknown_supplier_dimensions(session, company, {}) is None

  async def test_passes_any_bag_while_the_company_has_dimensions_off(self, session: AsyncSession, company: UUID) -> None:
    assert await refuse_unknown_supplier_dimensions(session, company, {"1": "FAST01"}) is None

  async def test_refuses_an_archived_value_naming_it(self, session: AsyncSession, company: UUID) -> None:
    await archived_property_code(session, company)
    refused = await refuse_unknown_supplier_dimensions(session, company, {"1": "FAST01"})
    assert refused is not None
    assert (refused.ok, refused.code, refused.details["field"]) == (False, "DIMENSION_VALIDATION_FAILED", "default_dimensions")
    [issue] = refused.details["issues"]
    assert (issue["sie_dim_no"], issue["code"], issue["reason"]) == ("1", "FAST01", "archived_value")


@pytest.mark.asyncio
class TestArchiveSupplier:
  """archive_supplier (crm#1796): a supplier with an open supplier invoice stays; otherwise archived_at is set and the row
  is kept."""

  async def stored(self, session: AsyncSession, supplier: UUID) -> dict[str, Any]:
    stored = await row(session, "suppliers", supplier)
    return {"archived_at": stored["archived_at"], "is_active": stored["is_active"]}

  async def test_answers_not_found_for_an_id_that_is_no_uuid(self, ctx: OperationContext) -> None:
    outcome = await archive_supplier(ctx, "not-a-uuid")
    assert (outcome.ok, outcome.code) == (False, "SUPPLIER_NOT_FOUND")

  @pytest.mark.parametrize("dry_run", [True, False])
  async def test_refuses_while_an_open_supplier_invoice_names_the_supplier_on_the_dry_run_too(
    self, session: AsyncSession, company: UUID, user: User, ctx: OperationContext, dry_run: bool
  ) -> None:
    supplier = await insert_supplier(session, company, user.id)
    await supplier_invoice(session, company, user, supplier, 1, status="registered")
    await supplier_invoice(session, company, user, supplier, 2, status="disputed")
    outcome = await archive_supplier(ctx, str(supplier), dry_run=dry_run)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "SUPPLIER_HAS_INVOICES", {"open_invoice_count": 2})
    assert await self.stored(session, supplier) == {"archived_at": None, "is_active": True}

  async def test_counts_only_the_open_statuses_of_this_company_and_supplier(
    self, session: AsyncSession, company: UUID, user: User, ctx: OperationContext
  ) -> None:
    supplier, other = await insert_supplier(session, company, user.id), await insert_supplier(session, company, user.id, name="Annan AB")
    await supplier_invoice(session, company, user, supplier, 1, status="paid")
    await supplier_invoice(session, company, user, supplier, 2, status="credited")
    await supplier_invoice(session, company, user, other, 3, status="registered")
    await supplier_invoice(session, await make_company(session, user), user, supplier, 4, status="registered")
    assert (await archive_supplier(ctx, str(supplier), dry_run=True)).ok
    for n, status in enumerate(OPEN_SUPPLIER_INVOICE_STATUSES, start=1):
      await supplier_invoice(session, company, user, supplier, 10 + n, status=status)
      assert (await archive_supplier(ctx, str(supplier), dry_run=True)).details == {"open_invoice_count": n}

  async def test_previews_the_supplier_as_archived_and_writes_nothing_on_a_dry_run(
    self, session: AsyncSession, company: UUID, user: User, ctx: OperationContext
  ) -> None:
    supplier = await insert_supplier(session, company, user.id, name="Elnät AB")
    outcome = await archive_supplier(ctx, str(supplier), dry_run=True)
    assert outcome.ok
    assert outcome.dry_run
    assert outcome.preview
    assert {k: outcome.preview[k] for k in ("id", "supplier_id", "name")} == {"id": str(supplier), "supplier_id": str(supplier), "name": "Elnät AB"}
    assert outcome.preview["archived_at"].endswith("Z")
    assert await self.stored(session, supplier) == {"archived_at": None, "is_active": True}

  @pytest.mark.parametrize("dry_run", [True, False])
  async def test_answers_not_found_for_a_supplier_of_another_company(self, session: AsyncSession, user: User, ctx: OperationContext, dry_run: bool) -> None:
    supplier = await insert_supplier(session, await make_company(session, user), user.id)
    outcome = await archive_supplier(ctx, str(supplier), dry_run=dry_run)
    assert (outcome.ok, outcome.code) == (False, "SUPPLIER_NOT_FOUND")
    assert await self.stored(session, supplier) == {"archived_at": None, "is_active": True}

  async def test_sets_archived_at_and_the_legacy_is_active_flag_and_deletes_nothing(
    self, session: AsyncSession, company: UUID, user: User, ctx: OperationContext
  ) -> None:
    supplier = await insert_supplier(session, company, user.id, name="Elnät AB")
    await supplier_invoice(session, company, user, supplier, 1, status="paid")
    outcome = await archive_supplier(ctx, str(supplier))
    assert outcome.ok
    stored = await self.stored(session, supplier)
    assert stored["archived_at"] is not None
    assert stored["is_active"] is False
    record, error = await read_supplier_record(session, company, supplier)
    assert error is None
    assert outcome.data == record
    assert record is not None
    assert record["archived_at"] is not None
    # An archived supplier goes through again.
    assert (await archive_supplier(ctx, str(supplier))).ok

  async def test_hands_a_database_error_to_the_door(self, session: AsyncSession, company: UUID, user: User, ctx: OperationContext) -> None:
    supplier = await insert_supplier(session, company, user.id)
    await refuse(session, "suppliers", errcode="57014")
    outcome = await archive_supplier(ctx, str(supplier))
    assert (outcome.ok, outcome.code) == (False, "SUPPLIER_UPDATE_FAILED")
    assert outcome.error is not None


@pytest.mark.asyncio
class TestSupplierRecord:
  async def test_reads_one_supplier_of_the_company_without_its_scoping_columns(self, session: AsyncSession, company: UUID, user: User) -> None:
    supplier = await insert_supplier(session, company, user.id)
    record, _ = await read_supplier_record(session, company, supplier)
    assert record is not None
    assert tuple(record) == SUPPLIER_RECORD_KEYS
    assert str(SupplierRecordSchema.model_validate(record).id) == str(supplier)
    assert set(SUPPLIER_RECORD_KEYS) == set(SUPPLIER_COLUMNS)
    assert await read_supplier_record(session, uuid4(), supplier) == (None, None)
