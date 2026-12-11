"""Re-record the owner values and helpers platform.delta.04 copied for the mails (RULINGS 1), auth's invitation
lifetime, invoicing's Autogiro text and payer number, and invoicing's säte helper.

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_platform_owner_values.py # writes the *.expected.json.gz files

| Fixture                                           | TS                                                          | Python                                                     |
| ------------------------------------------------- | ----------------------------------------------------------- | ---------------------------------------------------------- |
| platform/mail_owner_values.expected.json.gz       | platform_owner_values_oracle.ts#ownerValues                 | api.auth.invite_ttl, api.invoices.payment_rows              |
| platform/autogiro_payer_number.expected.json.gz   | src/lib/invoices/payment-rows.ts#invoiceAutogiroPayerNumber | api.invoices.payment_rows.invoice_autogiro_payer_number     |
| platform/seller_registered_office.expected.json.gz | src/lib/invoices/seller-registered-office.ts#sellerRegisteredOffice | api.invoices.seller_registered_office            |
| platform/kontantmetod_vat_owner_values.expected.json.gz | platform_kontantmetod_owner_values_oracle.ts#kontantmetodVatOwnerValues | api.reports.service, api.bookkeeping.kontantmetod_cutoff |
| platform/link_basis_values.expected.json.gz       | platform_link_basis_oracle.ts#linkBasisValues               | api.common.link_basis, the six link tables' CHECKs          |
| platform/tests09_values.expected.json.gz          | platform_tests09_oracle.ts#tests09Values                    | api.bookkeeping.ore_rounding, api.bookkeeping.fx_settlement, api.common.invariants.org_number, the kept org_number_key / normalize_org_number |

The kontantmetod values are the owner values platform.tests.08 copied for the kontantmetod new-year payment suite; the
link-basis values pin platform.tests.09's port of the SQL resolve_link_basis; the tests09 values are the TS side of
the SQL-versus-TS tables of tests/pg/ore-settlement-residual-parity and tests/pg/org-number-key.
"""

import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent))

from record_platform_mail import PLATFORM, RUN, record  # noqa: E402

TEXTS: list[object] = [None, "", " ", "556677", "  556677 ", " 556677 ", "﻿1﻿", "​", "　x　", "\t\n12\r", 556677, True]
BOOKED_CODES = [
  "TRANSACTION_ALREADY_CATEGORIZED",
  "MATCH_INVOICE_TX_ALREADY_BOOKED",
  "MATCH_SI_TX_ALREADY_BOOKED",
  "BATCH_TX_ALREADY_BOOKED",
  "BULK_BOOK_TX_ALREADY_BOOKED",
  "SOME_OTHER_CODE",
]
BOOKED_DETAILS: list[object] = [
  None,
  "A12",
  [],
  {},
  {"voucher": ""},
  {"voucher": 12},
  {"voucher": "A12"},
  {"voucher": "A12", "storno_allowed": True},
  {"voucher": "A12", "storno_allowed": "true"},
  {"voucher": "A12", "undo": "unlink"},
  {"voucher": "A12", "undo": "reverse_voucher"},
  {"voucher": "A12", "undo": "uncategorize"},
  {"voucher": "A31", "via": "named"},
  {"voucher": "A31", "via": "named", "undo": "reverse_voucher"},
  {"journal_entry_id": "je-1", "via": "named"},
  {"journal_entry_id": 7, "via": "named"},
  {"via": "named"},
  {"voucher": "", "journal_entry_id": "je-2", "via": "named"},
]
REFUSAL_MESSAGES = [
  "",
  'Cannot write to locked/closed fiscal period "2025" (is_closed=t, locked_at=2026-01-31)',
  "CANNOT WRITE TO LOCKED/CLOSED FISCAL PERIOD",
  "Cannot attach documents to entries in a locked/closed fiscal period",
  "Failed to link document: cannot attach documents to entries in a LOCKED/CLOSED fiscal period",
  "Bokföringen är låst t.o.m. 2025-12-31.",
  "bokföringen är låst",
  "Fiscal period is locked for tax adjustments",
  "fiscal period is locked for TAX DEPRECIATION ELECTIONS",
  "Fiscal period is locked for tax",
  "Cannot dispose asset in a locked or closed fiscal period",
  "Cannot dispose asset in a Locked or Closed fiscal period",
  "Bookkeeping is locked through 2025-12-31",
  "bookkeeping is locked through 2025-12-31",
  "duplicate key value violates unique constraint",
]
FORMS = ["aktiebolag", "enskild_firma", "handelsbolag", "kommanditbolag", "ekonomisk_forening", "ideell_forening", "stiftelse", "bogus", None]


def main() -> None:
  with TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("parity:platform_owner_values_oracle.ts", "ownerValues", [[]], PLATFORM / "mail_owner_values.expected.json.gz", t)
    kontantmetod_cases = t / "kontantmetod_vat_owner_values.cases.json"
    kontantmetod_cases.write_text(json.dumps({"cases": [{"args": []}]}))
    subprocess.run(
      [
        "node",
        str(RUN),
        "parity:platform_kontantmetod_owner_values_oracle.ts",
        "kontantmetodVatOwnerValues",
        str(kontantmetod_cases),
        "--out",
        str(PLATFORM / "kontantmetod_vat_owner_values.expected.json.gz"),
        "--conditions",
        "react-server",
      ],
      check=True,
    )
    record("parity:platform_link_basis_oracle.ts", "linkBasisValues", [[]], PLATFORM / "link_basis_values.expected.json.gz", t)
    record("parity:platform_tests09_oracle.ts", "tests09Values", [[]], PLATFORM / "tests09_values.expected.json.gz", t)
    record(
      "src/lib/invoices/payment-rows.ts",
      "invoiceAutogiroPayerNumber",
      [[{"autogiro_payer_number": v}] for v in TEXTS] + [[{}]],
      PLATFORM / "autogiro_payer_number.expected.json.gz",
      t,
    )
    record(
      "src/lib/errors/match-si-tx-already-booked.ts",
      "bankRowAlreadyBookedMessages",
      [[code, details] for code in BOOKED_CODES for details in BOOKED_DETAILS],
      PLATFORM / "bank_row_already_booked.expected.json.gz",
      t,
    )
    record("src/lib/errors/database-refusal.ts", "databaseRefusal", [[m] for m in REFUSAL_MESSAGES], PLATFORM / "database_refusal.expected.json.gz", t)
    record(
      "src/lib/invoices/seller-registered-office.ts",
      "sellerRegisteredOffice",
      [[{"entity_type": form, "registered_office": v}] for form in FORMS for v in TEXTS] + [[{"entity_type": "aktiebolag"}]],
      PLATFORM / "seller_registered_office.expected.json.gz",
      t,
    )


if __name__ == "__main__":
  main()
