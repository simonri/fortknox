"""Re-record the owner values and helpers platform.delta.04 copied for the mails (RULINGS 1): auth's invitation
lifetime, invoicing's Autogiro text and payer number, and invoicing's säte helper.

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_platform_owner_values.py # writes the *.expected.json.gz files

| Fixture                                           | TS                                                          | Python                                                     |
| ------------------------------------------------- | ----------------------------------------------------------- | ---------------------------------------------------------- |
| platform/mail_owner_values.expected.json.gz       | platform_owner_values_oracle.ts#ownerValues                 | api.auth.invite_ttl, api.invoices.payment_rows              |
| platform/autogiro_payer_number.expected.json.gz   | src/lib/invoices/payment-rows.ts#invoiceAutogiroPayerNumber | api.invoices.payment_rows.invoice_autogiro_payer_number     |
| platform/seller_registered_office.expected.json.gz | src/lib/invoices/seller-registered-office.ts#sellerRegisteredOffice | api.invoices.seller_registered_office            |
"""

import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent))

from record_platform_mail import PLATFORM, record  # noqa: E402

TEXTS: list[object] = [None, "", " ", "556677", "  556677 ", " 556677 ", "﻿1﻿", "​", "　x　", "\t\n12\r", 556677, True]
FORMS = ["aktiebolag", "enskild_firma", "handelsbolag", "kommanditbolag", "ekonomisk_forening", "ideell_forening", "stiftelse", "bogus", None]


def main() -> None:
  with TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("parity:platform_owner_values_oracle.ts", "ownerValues", [[]], PLATFORM / "mail_owner_values.expected.json.gz", t)
    record(
      "src/lib/invoices/payment-rows.ts",
      "invoiceAutogiroPayerNumber",
      [[{"autogiro_payer_number": v}] for v in TEXTS] + [[{}]],
      PLATFORM / "autogiro_payer_number.expected.json.gz",
      t,
    )
    record(
      "src/lib/invoices/seller-registered-office.ts",
      "sellerRegisteredOffice",
      [[{"entity_type": form, "registered_office": v}] for form in FORMS for v in TEXTS] + [[{"entity_type": "aktiebolag"}]],
      PLATFORM / "seller_registered_office.expected.json.gz",
      t,
    )


if __name__ == "__main__":
  main()
