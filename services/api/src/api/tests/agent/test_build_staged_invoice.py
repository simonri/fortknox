"""Port of src/lib/pending-operations/__tests__/describe-invoice-build-refusal.test.ts, and build_staged_invoice on real rows. Accounted
tests the build through its MCP tool and executor (create-invoice-builder-parity.test.ts, in the mcp chunks); what the params accept and
every refusal text are pinned to Accounted in tests/parity/agent/test_parity_agent_api11_part2.py."""

from copy import deepcopy
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.agent.pending.build_staged_invoice import StagedInvoiceBuild, build_staged_invoice, describe_invoice_build_refusal
from api.invoices.build_invoice_write import BuildResult
from api.invoices.rot_rut_rules import DEDUCTION_INVOICE_ONLY_ERROR
from api.models.user import User
from api.tests.invoicing.conftest import install, upsert_settings
from api.tests.invoicing.test_build_invoice_write import make_customer
from api.tests.tenancy.conftest import make_company
from sqlalchemy.ext.asyncio import AsyncSession

ROT_REFUSED = "INVOICE_CREATE_ROT_RUT_VALIDATION"


class TestDescribeInvoiceBuildRefusal:
  def test_points_a_claim_on_a_quote_at_the_invoice_it_belongs_on_not_at_the_personnummer(self) -> None:
    text = describe_invoice_build_refusal(
      ROT_REFUSED, {"reason": "document_type", "documentType": "quote", "errors": [DEDUCTION_INVOICE_ONLY_ERROR], "warnings": []}
    )
    assert DEDUCTION_INVOICE_ONLY_ERROR in text
    assert "gnubok_convert_invoice" in text
    assert "customer card" not in text

  def test_does_not_send_a_delivery_note_to_a_conversion_that_refuses_it(self) -> None:
    text = describe_invoice_build_refusal(
      ROT_REFUSED, {"reason": "document_type", "documentType": "delivery_note", "errors": [DEDUCTION_INVOICE_ONLY_ERROR], "warnings": []}
    )
    assert "delivery note cannot be converted" in text

  def test_keeps_the_personnummer_hint_for_a_claim_refused_on_an_invoice(self) -> None:
    assert "customer card" in describe_invoice_build_refusal(ROT_REFUSED, {"errors": ["Personnummer krävs för ROT-avdrag."], "warnings": []})


LINE = {"description": "Konsulttid", "quantity": 2, "unit": "tim", "unit_price": 1000, "vat_rate": 25}
PARAMS: dict[str, Any] = {"customer_id": "c-1", "invoice_date": "2026-06-15", "due_date": "2026-07-15", "items": [LINE]}
ROT = {**LINE, "deduction_type": "rot", "labor_hours": 2, "work_type": "BYGG", "housing_designation": "Stockholm Söder 1:1"}


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> UUID:
  install(monkeypatch)
  company_id = await make_company(session, user)
  await upsert_settings(session, company_id, user.id, vat_registered=True)
  return company_id


async def build(session: AsyncSession, company: UUID, customer: dict[str, Any] | None = None, **params: Any) -> StagedInvoiceBuild:
  sent = {**PARAMS, **params}
  kept = deepcopy(sent)
  built = await build_staged_invoice(session, company_id=company, customer=customer or make_customer(), params=sent)
  assert sent == kept, "the staged params are not the builder's to change"
  return built


def invoice_of(built: StagedInvoiceBuild) -> BuildResult:
  assert built.ok, built
  assert built.build is not None
  return built.build


@pytest.mark.asyncio
class TestBuildStagedInvoice:
  async def test_an_invoice_with_what_was_staged(self, session: AsyncSession, company: UUID) -> None:
    built = await build(session, company, notes="Tack", your_reference=None, payment_link_url=" https://pay.test/1 ", default_dimensions={"6": "P1"})
    invoice = invoice_of(built).invoice_fields
    assert (built.is_quote, built.params["currency"]) == (False, "SEK")
    assert (invoice["subtotal"], invoice["vat_amount"], invoice["total"]) == (2000, 500, 2500)
    assert (invoice["notes"], invoice["payment_link_url"], invoice["qr_mode"]) == ("Tack", "https://pay.test/1", None)
    assert invoice["default_dimensions"] == {"6": "P1"}
    assert "delivery_address" not in invoice

  async def test_a_quote_keeps_how_long_it_is_valid_and_an_invoice_drops_it(self, session: AsyncSession, company: UUID) -> None:
    quote = await build(session, company, document_type="quote", valid_until="2026-07-01")
    assert quote.is_quote
    assert invoice_of(quote).invoice_fields["valid_until"] == "2026-07-01"
    assert invoice_of(await build(session, company, valid_until="2026-07-01")).invoice_fields.get("valid_until") is None
    missing = await build(session, company, document_type="quote")
    assert missing.validation is not None
    assert [issue.path for issue in missing.validation.issues] == [["valid_until"]]

  async def test_a_company_without_vat_bills_none_and_the_params_stay_what_was_sent(self, session: AsyncSession, company: UUID, user: User) -> None:
    await upsert_settings(session, company, user.id, vat_registered=False)
    built = await build(session, company)
    assert invoice_of(built).invoice_fields["vat_amount"] == 0
    assert built.params["items"][0]["vat_rate"] == 25

  @pytest.mark.parametrize("link", ["http://pay.test", "javascript:alert(1)", "x", " ", "https://pay.test/" + "x" * 2048])
  async def test_drops_a_link_that_is_not_https(self, session: AsyncSession, company: UUID, link: str) -> None:
    assert invoice_of(await build(session, company, payment_link_url=link)).invoice_fields.get("payment_link_url") is None

  async def test_drops_a_dimension_bag_that_no_longer_parses(self, session: AsyncSession, company: UUID) -> None:
    items = [{**LINE, "dimensions": {"6": 1}}, {**LINE, "dimensions": {"6": "P1"}}]
    built = await build(session, company, items=items, default_dimensions={"x": "y"})
    assert "dimensions" not in built.params["items"][0]
    assert built.params["items"][1]["dimensions"] == {"6": "P1"}
    assert invoice_of(built).invoice_fields["default_dimensions"] == {}

  async def test_a_rot_claim_takes_its_property_from_the_first_deduction_line(self, session: AsyncSession, company: UUID) -> None:
    customer = make_customer(customer_type="individual", personal_number="900101-9802")
    plain = {"line_type": "text", "description": "Arbete", "quantity": 0, "unit": "", "unit_price": 0}
    unplaced = {key: value for key, value in ROT.items() if key != "housing_designation"}
    built = invoice_of(await build(session, company, customer, items=[plain, ROT, unplaced]))
    assert [item["housing_designation"] for item in built.items] == [None, "Stockholm Söder 1:1", "Stockholm Söder 1:1"]
    assert built.invoice_fields["deduction_total"] > 0

  async def test_the_builders_refusal_comes_back_with_its_code(self, session: AsyncSession, company: UUID) -> None:
    refused = await build(session, company, items=[{**LINE, "vat_rate": 7}])
    assert not refused.ok
    assert refused.build is not None
    assert refused.build.code == "INVOICE_CREATE_VAT_RULE_VIOLATION"
    assert describe_invoice_build_refusal(refused.build.code, refused.build.details).startswith(
      'VAT rate 7% is not allowed for customer type "swedish_business".'
    )
