"""Source- and schema-shape pins of src/lib/invoices/__tests__ (invoicing.api.02), read against the Python ports:

- vat-rate-gate-parity.test.ts (18): every write path that validates an invoice line's VAT rate gates on the shared
  get_permitted_vat_rates (directly or through resolve_invoice_vat_rules), never on the picker default; the narrow
  customer projections that explain a treatment carry vat_number and country; no caller of build_invoice_write_data
  casts its customer. A path whose port has not landed yet is skipped until it does (its owner chunk is named).
- delivery-country-projections.test.ts (2): every hand-written invoice header projection that names vat_treatment and
  invoice_date carries delivery_country. The ports read SELECT i.* almost everywhere, so the guarded set is smaller
  than the TS's (one projection today, kontantmetod_cutoff).
- invoice-qr-mode-migration.test.ts (6): the QR-mode columns and CHECKs are asked of the migrated database (the
  migration is the baseline). 'writes no rows and drops nothing' and 'reloads the PostgREST schema cache' asked a
  Supabase migration file Fortknox does not have: the first is the baseline's by construction and there is no
  PostgREST (PLAN 4.1); both are asserted as the schema they left behind.
"""

import ast
import re
from pathlib import Path

import pytest
from api.common.shared_types import INVOICE_QR_MODES
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

API = Path(__file__).resolve().parents[2]

# The TS write gates and their Python ports (None: not ported yet, with the chunk that ports it). Doors that build
# through build_invoice_write_data (the v1 create and update routes, v1 bulk-create) have no gate of their own.
WRITE_GATES: dict[str, str | tuple[None, str]] = {
  "lib/invoices/build-invoice-write.ts": "invoices/build_invoice_write.py",
  "lib/invoices/self-billed-sale.ts": "invoices/self_billed_sale.py",
  "lib/invoices/recurring-schedule-service.ts": "invoices/recurring_schedule_service.py",
  "lib/pending-operations/commit.ts": (None, "agent (pending operations)"),
  "extensions/general/mcp-server/server.ts": (None, "mcp"),
}

EXPLAINING_PATHS_WITH_NARROW_CUSTOMER_SELECT: dict[str, tuple[None, str]] = {
  "app/api/v1/companies/[companyId]/invoices/route.ts": (None, "public_api.api"),
  "app/api/v1/companies/[companyId]/invoices/[id]/route.ts": (None, "public_api.api"),
  "app/api/v1/companies/[companyId]/invoices/bulk-create/route.ts": (None, "public_api.api"),
  "extensions/general/mcp-server/server.ts": (None, "mcp"),
}


def _source(target: str | tuple[None, str]) -> str:
  if isinstance(target, tuple):
    pytest.skip(f"not ported yet ({target[1]})")
  path = API / target
  if not path.exists():
    pytest.skip(f"not ported yet ({target})")
  return path.read_text()


def _production_files() -> list[Path]:
  return [p for p in API.rglob("*.py") if "tests" not in p.relative_to(API).parts]


def _string_literals(path: Path) -> list[str]:
  return [n.value for n in ast.walk(ast.parse(path.read_text())) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def _code_only(path: Path) -> str:
  """The module without docstrings and comments: prose that quotes an old call is not an offence."""
  tree = ast.parse(path.read_text())
  for node in ast.walk(tree):
    body = getattr(node, "body", None)
    if isinstance(body, list) and body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
      body.pop(0)
  return ast.unparse(tree)


class TestWriteGatesAgreeWithBuildInvoiceWriteData:
  @pytest.mark.parametrize("relative", list(WRITE_GATES))
  def test_gates_on_get_permitted_vat_rates(self, relative: str) -> None:
    source = _source(WRITE_GATES[relative])
    assert re.search(r"get_permitted_vat_rates\(|resolve_invoice_vat_rules\(|build_staged_invoice\(", source)

  @pytest.mark.parametrize("relative", list(WRITE_GATES))
  def test_does_not_gate_on_the_picker_default(self, relative: str) -> None:
    source = _source(WRITE_GATES[relative])
    assert "get_available_vat_rates" not in source


class TestPerInvoiceResolverKeepsTheCustomerGate:
  def test_resolve_invoice_vat_rules_gates_on_get_permitted_vat_rates(self) -> None:
    source = (API / "invoices/vat_rules.py").read_text()
    body = source[source.index("def resolve_invoice_vat_rules(") :]
    assert "get_permitted_vat_rates(" in body


class TestNarrowCustomerProjectionsCarryEveryInput:
  @pytest.mark.parametrize("relative", list(EXPLAINING_PATHS_WITH_NARROW_CUSTOMER_SELECT))
  def test_selects_vat_number_and_country_wherever_it_selects_vat_number_validated(self, relative: str) -> None:
    source = _source(EXPLAINING_PATHS_WITH_NARROW_CUSTOMER_SELECT[relative])
    assert re.search(r"explain_vat_treatment\(|build\.warnings", source)
    selects = [s for s in re.findall(r"SELECT\s+([^;]*?)\s+FROM\s+customers", source, re.I | re.S) if re.search(r"\bvat_number_validated\b", s)]
    assert selects
    for columns in selects:
      assert re.search(r"\bvat_number\b(?!_)", columns), columns
      assert re.search(r"\bcountry\b", columns), columns


class TestDoorsIntoBuildInvoiceWriteDataCannotCastAwayAMissingCustomerInput:
  def test_no_caller_of_build_invoice_write_data_casts_its_customer(self) -> None:
    offenders = []
    for path in _production_files():
      code = _code_only(path)
      if "build_invoice_write_data(" in code and re.search(r"\bcast\([^)]*\bcustomer\b", code):
        offenders.append(str(path.relative_to(API)))
    assert offenders == []


# ── delivery-country-projections.test.ts ──

# Projections that read an invoice header but never feed a booking, with the reason.
NOT_BOOKING: dict[str, str] = {
  # The completion queue's candidates for invoices imported by a provider migration (the TS's entry for
  # arcim-migration/lib/complete-invoice-lines.ts): those rows are bookkept in the source system and never state a
  # delivery.
  "invoices/completion_work.py": "import completion, no booking",
  # lib/invoices/register-booked-invoice.ts: registers an invoice the books already hold, or links the row the register
  # holds without its verifikat (crm#1302): no verifikat is ever written there.
  "invoices/register_booked_invoice.py": "registration of a booked invoice, no booking",
}

COLUMN_LIST = re.compile(r"^\s*[\w:!.*()]+(\s*,\s*[\w:!.*()]+)+\s*$")


def _projections() -> list[tuple[str, str]]:
  found = []
  for path in _production_files():
    for literal in _string_literals(path):
      projection = COLUMN_LIST.match(literal) or re.search(r"\bSELECT\b", literal, re.I)
      if projection and re.search(r"\bvat_treatment\b", literal) and re.search(r"\binvoice_date\b", literal) and not re.search(r"\bsupplier", literal):
        found.append((str(path.relative_to(API)), literal))
  return found


class TestInvoiceHeaderProjectionsCarryDeliveryCountry:
  def test_finds_the_hand_written_projections_it_guards(self) -> None:
    assert len(_projections()) >= 1

  def test_every_one_selects_delivery_country_or_is_a_documented_non_booking_read(self) -> None:
    missing = [relative for relative, literal in _projections() if not re.search(r"\bdelivery_country\b", literal) and relative not in NOT_BOOKING]
    assert missing == []


# ── invoice-qr-mode-migration.test.ts ──


async def _column(session: AsyncSession, table: str, column: str) -> dict[str, object]:
  row = (
    await session.execute(
      text("""
        SELECT data_type, is_nullable, column_default, col_description(format('public.%I', table_name)::regclass, ordinal_position) AS comment
        FROM information_schema.columns WHERE table_schema = 'public' AND table_name = :t AND column_name = :c
      """),
      {"t": table, "c": column},
    )
  ).one()
  return dict(row._mapping)


async def _check_values(session: AsyncSession, constraint: str) -> list[str]:
  definition = (await session.execute(text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n"), {"n": constraint})).scalar_one()
  return re.findall(r"'([^']*)'::text", definition)


@pytest.mark.asyncio
class TestInvoiceQrModeSchema:
  async def test_adds_the_company_default_as_not_null_default_auto(self, session: AsyncSession) -> None:
    column = await _column(session, "company_settings", "invoice_qr_mode")
    assert (column["data_type"], column["is_nullable"], column["column_default"]) == ("text", "NO", "'auto'::text")

  async def test_adds_the_per_invoice_override_as_a_nullable_column(self, session: AsyncSession) -> None:
    column = await _column(session, "invoices", "qr_mode")
    assert (column["data_type"], column["is_nullable"], column["column_default"]) == ("text", "YES", None)

  async def test_constrains_both_columns_to_exactly_the_modes_the_code_knows(self, session: AsyncSession) -> None:
    assert await _check_values(session, "company_settings_invoice_qr_mode_check") == list(INVOICE_QR_MODES)
    assert await _check_values(session, "invoices_qr_mode_check") == list(INVOICE_QR_MODES)

  async def test_documents_both_columns_and_marks_the_old_bank_app_switch_as_superseded(self, session: AsyncSession) -> None:
    assert (await _column(session, "company_settings", "invoice_qr_mode"))["comment"]
    assert (await _column(session, "invoices", "qr_mode"))["comment"]
    superseded = (await _column(session, "company_settings", "invoice_show_payment_qr"))["comment"]
    assert isinstance(superseded, str)
    assert superseded.startswith("Superseded")

  async def test_writes_no_rows_and_drops_nothing(self, session: AsyncSession) -> None:
    # The bank-app switch the modes superseded is kept, not dropped.
    assert (await _column(session, "company_settings", "invoice_show_payment_qr"))["data_type"] == "boolean"

  async def test_leaves_the_schema_readable_without_a_cache_reload(self, session: AsyncSession) -> None:
    # No PostgREST schema cache (PLAN 4.1): the columns are readable as soon as the migration ran.
    await session.execute(text("SELECT invoice_qr_mode FROM company_settings LIMIT 0"))
    await session.execute(text("SELECT qr_mode FROM invoices LIMIT 0"))
