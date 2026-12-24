"""Momsdeklaration findings (lib/reports/vat-declaration-checks.ts, reports.api.08).

Typed stub: only the finding codes lib/api/schemas.ts reads at the f55bc8614 pin, ported early by platform.delta.03
(stubs/platform.csv), and run_vat_declaration_checks for bookkeeping.api.15 (test_rc_basis_reconcile.py).
"""

from collections.abc import Mapping
from typing import Any, Literal, get_args

from api.common.port_stub import PortStub
from api.money import to_double

type VatDeclarationCheckCode = Literal[
  "RC_BASIS_MISSING",
  "RC_OUTPUT_MISSING",
  "RC_INPUT_VAT_MISMATCH",
  "SUMMA_MOMS_DRIFT",
  "TAXABLE_SALES_WITHOUT_OUTPUT",
  "IMPORT_BASE_WITHOUT_OUTPUT",
  "IMPORT_OUTPUT_WITHOUT_BASE",
  "OUTPUT_VAT_WITHOUT_SALES_BASE",
  "SALES_OUTPUT_VAT_SHORTFALL",
  "REVENUE_ACCOUNT_WITHOUT_RUTA",
  "VAT_ACCOUNT_WITHOUT_RUTA",
]
VAT_DECLARATION_CHECK_CODES: tuple[VatDeclarationCheckCode, ...] = get_args(VatDeclarationCheckCode.__value__)


def run_vat_declaration_checks(rutor: Mapping[str, Any], totals: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
  """runVatDeclarationChecks: the aggregate findings ({code, status, ...}) on a period's rutor and per-account totals."""
  raise PortStub("src/lib/reports/vat-declaration-checks.ts:runVatDeclarationChecks")


def self_assessed_vat_without_any_input_vat(rutor: Mapping[str, Any]) -> bool:
  """selfAssessedVatWithoutAnyInputVat (its body, for vat.api.02): beräknad utgående moms (rutor 30-32, 60-62) is booked
  and there is no deductible input VAT at all."""
  self_assessed = sum(to_double(rutor[ruta]) for ruta in ("ruta30", "ruta31", "ruta32", "ruta60", "ruta61", "ruta62"))
  return self_assessed > 0.5 and to_double(rutor["ruta48"]) <= 0.5
