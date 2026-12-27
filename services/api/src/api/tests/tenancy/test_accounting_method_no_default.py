"""Ratchet: no new accrual default for the accounting method (port of
src/lib/company/__tests__/accounting-method-no-default.test.ts, accounted#58).

A missing or failed read of company_settings.accounting_method used to be replaced by faktureringsmetoden on ~20
booking paths, so a kontantmetod invoice's payment booked as a 1510 clearing with no revenue and no moms. Booking paths
read the method through require_accounting_method / check_accounting_method (api.companies.accounting_method), which
refuse.

The sites left below are not reads of the setting on a booking path: pure helpers handed an already validated value,
display and form defaults in the UI, rows whose read was already checked, and the settings-change guard. A file may go
below its ceiling, never above it, and no other file may gain one: a new booking path takes require_accounting_method
instead.

The scan covers both trees Accounted's src became: the API's Python (`or "accrual"`, `else "accrual"`) and the web's
TypeScript (`|| "accrual"`, `?? "accrual"`). Its ceilings are Fortknox's own: the files marked "until its delta" were
ported at the previous pin, before Accounted moved them to requireAccountingMethod, and their owners' delta chunks
bring them down (docs/port/FOLLOWUPS.md).
"""

import os
import re
from pathlib import Path

_REPO = Path(__file__).resolve().parents[6]
_API = _REPO / "services/api/src/api"
_WEB = _REPO / "apps/web/src"

_PY_DEFAULT = re.compile(r"""(?:\bor|\belse)\s+["']accrual["']""")
_TS_DEFAULT = re.compile(r"""(?:\|\||\?\?)\s*["']accrual["']""")

CEILINGS: dict[str, int] = {
  # Pure helpers: the caller hands in a value it already validated.
  "api/bookkeeping/booking_mode.py": 1,
  "web/lib/bookkeeping/booking-mode.ts": 2,
  "api/invoices/apply_supplier_payment.py": 1,
  "api/currency/revaluation.py": 1,
  # The settings row was read with its error checked before the fallback.
  "api/invoices/book_service.py": 2,
  "api/supplier_invoices/book_service.py": 1,
  "api/invoices/send_endpoints.py": 1,
  "api/invoices/credit_invoice.py": 1,
  "api/invoices/issue_and_book.py": 1,
  # Not the accounting method: the semesterlöneskuld method's default is also spelled "accrual".
  "api/salary/vacation_liability_method.py": 1,
  # Reports and UI: describe, never book (the server decides again).
  "api/reconciliation/unexplained/shared.py": 1,
  # The same ternary in src/lib/customer-loss/state.ts:133, ported as it is.
  "api/invoices/customer_loss_state.py": 1,
  "web/components/invoices/InvoicesPage.tsx": 1,
  "web/components/invoices/SendInvoiceDialog.tsx": 1,
  # The settings form and the mid-year change guard.
  "web/components/settings/sections/BookkeepingSettingsContent.tsx": 5,
  "api/companies/accounting_method_change.py": 1,
  # Ported at the previous pin; require_accounting_method replaces each with its owner's delta chunk.
  "api/documents/inbox_convert.py": 1,
  "api/invoices/batch_cash_method_guard.py": 1,
  "api/invoices/build_invoice_write.py": 1,
  "api/invoices/payment_endpoints.py": 1,
  "api/invoices/settle_invoice_payment.py": 1,
  "api/invoices/voucher_matching.py": 2,
  "api/supplier_invoices/create.py": 1,
  "api/supplier_invoices/credit.py": 1,
  "api/supplier_invoices/mark_paid_endpoints.py": 2,
  "api/supplier_invoices/voucher_settlement_rpc.py": 1,
  "api/transactions/invoice_match_endpoints.py": 2,
  "api/transactions/supplier_match_endpoints.py": 1,
}


def _scan(base: Path, prefix: str, pattern: re.Pattern[str], is_source: re.Pattern[str], skip: set[str]) -> dict[str, int]:
  counts: dict[str, int] = {}
  for root, dirs, files in os.walk(base):
    dirs[:] = [d for d in dirs if d not in skip]
    for name in files:
      if not is_source.search(name):
        continue
      path = Path(root) / name
      n = len(pattern.findall(path.read_text(encoding="utf-8")))
      if n > 0:
        counts[f"{prefix}/{path.relative_to(base).as_posix()}"] = n
  return counts


def accrual_defaults() -> dict[str, int]:
  return {
    **_scan(_API, "api", _PY_DEFAULT, re.compile(r"\.py$"), {"tests", "__pycache__"}),
    # Web tests are *.test.ts(x) and -*.test.tsx route files.
    **_scan(_WEB, "web", _TS_DEFAULT, re.compile(r"^(?!.*\.test\.tsx?$)(?!-).*\.tsx?$"), {"node_modules", "__tests__"}),
  }


class TestAccountingMethodNoNewAccrualDefault:
  def test_no_file_defaults_the_accounting_method_to_accrual_beyond_its_ceiling(self) -> None:
    over = [f"{file}: {n} (ceiling {CEILINGS.get(file, 0)})" for file, n in accrual_defaults().items() if n > CEILINGS.get(file, 0)]
    assert over == [], "Read the method with require_accounting_method / check_accounting_method (api.companies.accounting_method) instead of defaulting it"

  def test_the_scan_sees_the_known_sites_guards_against_a_broken_matcher(self) -> None:
    defaults = accrual_defaults()
    assert defaults.get("api/bookkeeping/booking_mode.py", 0) > 0
    assert defaults.get("web/lib/bookkeeping/booking-mode.ts", 0) > 0
