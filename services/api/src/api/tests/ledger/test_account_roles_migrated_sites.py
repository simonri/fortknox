"""Port of src/lib/bookkeeping/account-roles/__tests__/migrated-sites.test.ts: the exported constants that moved from a
BAS literal onto an account role keep the exact literal they had, so every booking, proposal, match and report that
reads them is unchanged.

needs_stub: the constants of modules not ported at the pin wait for their owners, imported inside the case so the
file collects meanwhile. VAT_SETTLEMENT_ACCOUNT, VAT_REFUND_ACCOUNT and VAT_ROUNDING_ACCOUNT are reports'
lib/reports/vat-settlement.ts and KPI_DEFINITIONS its lib/reports/kpi-definitions.ts; FX_GAIN_ACCOUNT and
FX_LOSS_ACCOUNT are the head additions to bookkeeping's lib/bookkeeping/ore-rounding.ts (its delta row).
"""

from typing import Any

import pytest
from api.accounts.account_roles import PINNED_JURISDICTION, AccountRole, resolve_account_role
from api.bookkeeping.overpayment import CUSTOMER_ADVANCE_ACCOUNT
from api.invoices.apply_invoice_payment import ROT_RUT_RECEIVABLE_ACCOUNT
from api.money import ORE_ROUNDING_ACCOUNT
from api.reconciliation.cash_account_scope import DEFAULT_SETTLEMENT_ACCOUNT
from api.reconciliation.manual_reconciliation import SPECIFICATION_PROVIDERS

VAT_SETTLEMENT = pytest.mark.needs_stub("src/lib/reports/vat-settlement.ts (reports)")
KPI = pytest.mark.needs_stub("src/lib/reports/kpi-definitions.ts:KPI_DEFINITIONS (reports)")
ORE_ROUNDING_HEAD = pytest.mark.needs_stub("src/lib/bookkeeping/ore-rounding.ts:FX_GAIN_ACCOUNT/FX_LOSS_ACCOUNT (bookkeeping delta)")


def _vat_settlement(name: str) -> Any:
  from api.reports import vat_settlement  # type: ignore[attr-defined]

  return getattr(vat_settlement, name)


class TestSitesMovedOntoAccountRolesKeepTheirAccount:
  def test_default_settlement_account_reconciliation_default(self) -> None:
    assert DEFAULT_SETTLEMENT_ACCOUNT == "1930"

  @VAT_SETTLEMENT
  @pytest.mark.parametrize(("name", "literal"), [("VAT_SETTLEMENT_ACCOUNT", "2650"), ("VAT_REFUND_ACCOUNT", "1650"), ("VAT_ROUNDING_ACCOUNT", "3740")])
  def test_vat_settlement_constant(self, name: str, literal: str) -> None:
    assert _vat_settlement(name) == literal

  def test_the_manual_reconciliation_still_specifies_1510_and_2440_from_the_reskontra(self) -> None:
    assert SPECIFICATION_PROVIDERS["1510"]["key"] == "ar"
    assert SPECIFICATION_PROVIDERS["2440"]["key"] == "ap"
    assert list(SPECIFICATION_PROVIDERS) == ["1510", "2440", "2920", "2940"]

  @KPI
  def test_the_outstanding_receivables_kpi_still_reads_1510(self) -> None:
    from api.reports.kpi_definitions import KPI_DEFINITIONS  # type: ignore[import-not-found]

    assert next(d for d in KPI_DEFINITIONS if d["id"] == "outstandingReceivables")["defaultAccounts"] == ["1510"]

  def test_lib_money_s_oresavrundning_account_is_the_rounding_role(self) -> None:
    assert resolve_account_role(PINNED_JURISDICTION, "rounding") == ORE_ROUNDING_ACCOUNT


class TestPostingConstantsTheSlice2RolesDescribe:
  """Account roles slice 2 moves read-side and preview sites only. The posting modules keep their own constants for
  the roles it adds; each is pinned to its role here, so a preview or report that now reads the role and the posting
  it describes agree to the account."""

  @pytest.mark.parametrize(
    ("value", "role", "literal"),
    [
      pytest.param(CUSTOMER_ADVANCE_ACCOUNT, "customer_advances", "2420", id="CUSTOMER_ADVANCE_ACCOUNT (overpayment)"),
      pytest.param(ROT_RUT_RECEIVABLE_ACCOUNT, "rot_rut_receivable", "1513", id="ROT_RUT_RECEIVABLE_ACCOUNT (apply_invoice_payment)"),
    ],
  )
  def test_is_its_role(self, value: str, role: AccountRole, literal: str) -> None:
    assert value == literal
    assert resolve_account_role(PINNED_JURISDICTION, role) == value

  @ORE_ROUNDING_HEAD
  @pytest.mark.parametrize(("name", "role", "literal"), [("FX_GAIN_ACCOUNT", "operating_fx_gain", "3960"), ("FX_LOSS_ACCOUNT", "operating_fx_loss", "7960")])
  def test_ore_rounding_fx_account_is_its_role(self, name: str, role: AccountRole, literal: str) -> None:
    from api.bookkeeping import ore_rounding

    value = getattr(ore_rounding, name)
    assert value == literal
    assert resolve_account_role(PINNED_JURISDICTION, role) == value
