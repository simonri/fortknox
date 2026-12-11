"""Momsdeklaration findings (lib/reports/vat-declaration-checks.ts, reports.api.08).

Typed stub: only the finding codes lib/api/schemas.ts reads at the f55bc8614 pin, ported early by platform.delta.03
(stubs/platform.csv).
"""

from typing import Literal, get_args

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
