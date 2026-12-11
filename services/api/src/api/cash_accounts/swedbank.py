"""Swedbank's own ids on a pain.001 payment file (lib/payments/swedbank.ts, banking.api.17).

Typed stub: only what lib/api/schemas.ts reads at the f55bc8614 pin, ported early by platform.delta.03
(stubs/platform.csv).
"""

import re

# JS regex sources, matched with api.common.zod.compile_js_regex.
SWEDBANK_SIGNER_ID_PATTERN = r"^\d{9}ORI\d{4}$"
SWEDBANK_CORPORATE_PAY_ID_PATTERN = r"^\d{9}CPO\d{4}$"
# The ISO 20022 1.0 agreement number (06 + organisationsnummer + B001/R001), never a 2.0 id.
SWEDBANK_ISO1_AGREEMENT_PATTERN = r"^06\d{10}[BR]\d{3}$"

# JS \s: Unicode White_Space plus BOM.
_SPACE_OR_HYPHEN = re.compile("[\t\n\v\f\r    -     　﻿-]")


def normalize_swedbank_id(raw: str) -> str:
  """raw.replace(/[\\s-]/g, '').toUpperCase() (str.upper is the same full Unicode case mapping)."""
  return _SPACE_OR_HYPHEN.sub("", raw).upper()
