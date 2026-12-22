"""Port of src/lib/bookkeeping/__tests__/import-vat-base.test.ts (17 cases): importmoms is booked with its
beskattningsunderlag. The company's momsruta per account (fetch_dynamic_vat_accounts, a reports stub) is stood in, as
the TS mocked it."""

from collections.abc import Mapping, Sequence
from typing import Any

import pytest
from api.bookkeeping.import_vat_base import (
  IMPORT_VAT_WITHOUT_BASE_CODE,
  account_ruta_for,
  assert_corrected_import_vat_base,
  import_vat_without_base,
  refuse_corrected_import_vat_without_base,
  refuse_import_vat_without_base,
)
from api.bookkeeping.service import ImportVatWithoutBaseError
from api.bookkeeping.template_library import apply_template
from api.common.port_stub import PortStub
from api.reports import vat_revenue_accounts
from sqlalchemy.ext.asyncio import AsyncSession

type Lines = Sequence[Mapping[str, Any]]


def dynamic_with(mappings: Mapping[str, str] | None = None, explicit_only: Sequence[str] = ()) -> dict[str, Any]:
  routed = mappings or {}
  return {
    "mappingByAccount": {a: {"box": box, "side": "debit" if box == "ruta50" or box.startswith("ruta2") else "credit"} for a, box in routed.items()},
    "explicitAccounts": {*routed, *explicit_only},
  }


BAS_ONLY = account_ruta_for(dynamic_with())


def line(account: str, debit: Any = 0, credit: Any = 0) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit}


# The shape the production rows carry (#83): a company's own mall puts the fiktiv moms on 2615 beside an EU purchase on
# 4515, paid from 1930.
MALL_SHAPE = [line("4515", 1000), line("2645", 250), line("2615", 0, 250), line("1930", 0, 1000)]


def swapped(account: str, other: str) -> list[dict[str, Any]]:
  return [{**row, "account_number": other} if row["account_number"] == account else row for row in MALL_SHAPE]


class TestImportVatWithoutBase:
  def test_names_importmoms_credited_with_no_ruta_50_line(self) -> None:
    assert import_vat_without_base(MALL_SHAPE, BAS_ONLY) == ["2615"]

  def test_passes_importmoms_booked_with_its_base(self) -> None:
    for base in ("4545", "4546", "4547"):
      assert import_vat_without_base(swapped("4515", base), BAS_ONLY) is None

  def test_passes_a_reverse_charge_purchase_on_2614_and_a_booking_with_no_importmoms(self) -> None:
    assert import_vat_without_base(swapped("2615", "2614"), BAS_ONLY) is None
    assert import_vat_without_base([line("6540", 800), line("2641", 200), line("1930", 0, 1000)], BAS_ONLY) is None

  def test_does_not_check_a_debit_on_2615_the_reversal_side_of_a_credited_import(self) -> None:
    assert import_vat_without_base([line("1930", 1000), line("2615", 250), line("2645", 0, 250), line("6540", 0, 1000)], BAS_ONLY) is None

  def test_reads_the_company_momsruta_2615_routed_to_ruta_30_is_no_importmoms(self) -> None:
    assert import_vat_without_base(MALL_SHAPE, account_ruta_for(dynamic_with({"2615": "ruta30"}))) is None

  def test_takes_a_company_account_with_momskod_import_goods_as_the_base(self) -> None:
    lines = swapped("4515", "4548")
    assert import_vat_without_base(lines, BAS_ONLY) == ["2615"]
    assert import_vat_without_base(lines, account_ruta_for(dynamic_with({"4548": "ruta50"}))) is None

  def test_refuses_an_account_the_company_routed_to_ruta_60_itself_and_drops_a_4545_it_classified_elsewhere(self) -> None:
    lines = swapped("2615", "2617")
    assert import_vat_without_base(lines, BAS_ONLY) is None
    assert import_vat_without_base(lines, account_ruta_for(dynamic_with({"2617": "ruta60"}))) == ["2617"]
    assert import_vat_without_base(swapped("4515", "4545"), account_ruta_for(dynamic_with(explicit_only=["4545"]))) == ["2615"]

  def test_reads_amounts_typed_in_a_form(self) -> None:
    lines = [line("4515", "1000.00", ""), line("2645", "250.00", ""), line("2615", "", "250.00"), line("1930", "", "1000.00")]
    assert import_vat_without_base(lines, BAS_ONLY) == ["2615"]

  def test_refuses_the_lines_apply_template_builds_from_a_mall_without_an_import_base(self) -> None:
    def mall(business: str) -> list[dict[str, Any]]:
      return [
        {"account": "1930", "label": "Företagskonto", "side": "credit", "type": "settlement", "ratio": 1},
        {"account": business, "label": "Varor", "side": "debit", "type": "business", "ratio": 1},
        {"account": "2615", "label": "Utgående moms import av varor, 25 %", "side": "credit", "type": "vat", "vat_rate": 0.25},
        {"account": "2645", "label": "Beräknad ingående moms", "side": "debit", "type": "vat", "vat_rate": 0.25},
      ]

    assert import_vat_without_base(apply_template(mall("4548"), 1000), BAS_ONLY) == ["2615"]
    assert import_vat_without_base(apply_template(mall("4531"), 1000), BAS_ONLY) == ["2615"]
    assert import_vat_without_base(apply_template(mall("4545"), 1000), BAS_ONLY) is None


class Chart:
  """The company's chart as fetch_dynamic_vat_accounts answers it; `reads` are the companies asked for."""

  def __init__(self) -> None:
    self.answer: dict[str, Any] | Exception = dynamic_with()
    self.reads: list[Any] = []

  async def fetch(self, _session: AsyncSession, company_id: Any) -> dict[str, Any]:
    self.reads.append(company_id)
    if isinstance(self.answer, Exception):
      raise self.answer
    return self.answer


@pytest.fixture
def chart(monkeypatch: pytest.MonkeyPatch) -> Chart:
  stand_in = Chart()
  monkeypatch.setattr(vat_revenue_accounts, "fetch_dynamic_vat_accounts", stand_in.fetch)
  return stand_in


@pytest.mark.asyncio
class TestRefuseImportVatWithoutBase:
  async def test_refuses_the_mall_shape_with_the_code_the_accounts_and_a_message_naming_the_fix(self, session: AsyncSession, chart: Chart) -> None:
    refusal = await refuse_import_vat_without_base(session, "company-1", MALL_SHAPE)
    assert refusal is not None
    assert (refusal.code, refusal.details) == (IMPORT_VAT_WITHOUT_BASE_CODE, {"import_vat_accounts": ["2615"]})
    for part in ("4545, 4546 eller 4547", "2614, 2624 eller 2634", "Bokföringsmallar"):
      assert part in refusal.message_sv
    assert "box 50" in refusal.message_en
    assert chart.reads == ["company-1"]

  async def test_reads_no_chart_for_a_booking_that_cannot_carry_importmoms(self, session: AsyncSession, chart: Chart) -> None:
    lines = [line("3001", 0, 800), line("2611", 0, 200), line("1930", 1000)]
    assert await refuse_import_vat_without_base(session, "company-1", lines) is None
    assert chart.reads == []

  async def test_passes_when_the_company_routed_2615_elsewhere(self, session: AsyncSession, chart: Chart) -> None:
    chart.answer = dynamic_with({"2615": "ruta30"})
    assert await refuse_import_vat_without_base(session, "company-1", MALL_SHAPE) is None

  async def test_refuses_nothing_when_the_chart_cannot_be_read(self, session: AsyncSession, chart: Chart) -> None:
    chart.answer = RuntimeError("timeout")
    assert await refuse_import_vat_without_base(session, "company-1", MALL_SHAPE) is None

  async def test_surfaces_a_missing_port_of_the_chart_read(self, session: AsyncSession, chart: Chart) -> None:
    """Extra: a PortStub is not an unreadable chart."""
    chart.answer = PortStub("src/lib/reports/vat-revenue-accounts.ts:fetchDynamicVatAccounts")
    with pytest.raises(PortStub):
      await refuse_import_vat_without_base(session, "company-1", MALL_SHAPE)


@pytest.mark.asyncio
class TestRefuseCorrectedImportVatWithoutBase:
  """The rättelse doors (#94): judged on the lines the correction leaves."""

  async def test_refuses_the_shape_a_rattelse_keeps_worded_for_a_rattelse(self, session: AsyncSession, chart: Chart) -> None:
    refusal = await refuse_corrected_import_vat_without_base(session, "company-1", "bank_transaction", MALL_SHAPE)
    assert refusal is not None
    assert (refusal.code, refusal.details) == (IMPORT_VAT_WITHOUT_BASE_CODE, {"import_vat_accounts": ["2615"]})
    assert "Efter rättelsen" in refusal.message_sv
    assert "2614, 2624 eller 2634" in refusal.message_sv
    assert "Bokföringsmallar" not in refusal.message_sv
    assert "After the correction" in refusal.message_en

  async def test_passes_a_rattelse_that_takes_the_importmoms_out_or_adds_its_base(self, session: AsyncSession, chart: Chart) -> None:
    assert await refuse_corrected_import_vat_without_base(session, "company-1", "manual", swapped("2615", "2614")) is None
    assert await refuse_corrected_import_vat_without_base(session, "company-1", "manual", swapped("4515", "4545")) is None

  async def test_passes_the_balances_of_an_opening_balance_and_a_momsredovisning(self, session: AsyncSession, chart: Chart) -> None:
    balance = [line("2615", 0, 250), line("2099", 250)]
    assert await refuse_corrected_import_vat_without_base(session, "company-1", "opening_balance", balance) is None
    assert await refuse_corrected_import_vat_without_base(session, "company-1", "vat_settlement", balance) is None
    assert chart.reads == []
    assert await refuse_corrected_import_vat_without_base(session, "company-1", "manual", balance) is not None

  async def test_raises_the_typed_bookkeeping_error_for_a_door_that_raises(self, session: AsyncSession, chart: Chart) -> None:
    with pytest.raises(ImportVatWithoutBaseError) as refused:
      await assert_corrected_import_vat_base(session, "company-1", "manual", MALL_SHAPE)
    error: Any = refused.value
    assert (error.code, error.importVatAccounts) == ("IMPORT_VAT_WITHOUT_BASE", ["2615"])
    await assert_corrected_import_vat_base(session, "company-1", "manual", [])
