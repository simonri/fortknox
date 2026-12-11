"""Shared product contracts: the formats and bounds more than one consumer must agree on (port of
lib/invariants/index.ts). See README.md in this directory for what belongs here.

The Zod-style schema types are deliberately NOT re-exported here: import them from `api.common.invariants.zod`, so
code that does not validate request bodies keeps a clean import graph.
"""

from api.common.invariants.account_number import ACCOUNT_NUMBER_MESSAGE, ACCOUNT_NUMBER_RE, account_class, is_account_number
from api.common.invariants.fiscal_year import FISCAL_YEAR_MAX, FISCAL_YEAR_MESSAGE, FISCAL_YEAR_MIN, FISCAL_YEAR_RE, is_fiscal_year
from api.common.invariants.iso_date import (
  ISO_DATE_MESSAGE,
  ISO_DATE_MESSAGE_SV,
  ISO_DATE_RE,
  SANE_DATE_MAX_YEAR,
  SANE_DATE_MESSAGE,
  SANE_DATE_MIN_YEAR,
  is_iso_date_shaped,
  is_sane_date_string,
)
from api.common.invariants.org_number import (
  FilingIdentityError,
  format_org_number_display,
  has_invalid_org_number_check_digit,
  is_legal_person_org_number,
  is_org_number_shaped,
  is_valid_org_number,
  normalize_org_number,
  org_number_key,
  party_org_key,
  same_org_number,
  strip_org_number_formatting,
  swedish_number_kind,
  to_redovisare12,
)

__all__ = [
  "ACCOUNT_NUMBER_MESSAGE",
  "ACCOUNT_NUMBER_RE",
  "FISCAL_YEAR_MAX",
  "FISCAL_YEAR_MESSAGE",
  "FISCAL_YEAR_MIN",
  "FISCAL_YEAR_RE",
  "ISO_DATE_MESSAGE",
  "ISO_DATE_MESSAGE_SV",
  "ISO_DATE_RE",
  "SANE_DATE_MAX_YEAR",
  "SANE_DATE_MESSAGE",
  "SANE_DATE_MIN_YEAR",
  "FilingIdentityError",
  "account_class",
  "format_org_number_display",
  "has_invalid_org_number_check_digit",
  "is_account_number",
  "is_fiscal_year",
  "is_iso_date_shaped",
  "is_legal_person_org_number",
  "is_org_number_shaped",
  "is_sane_date_string",
  "is_valid_org_number",
  "normalize_org_number",
  "org_number_key",
  "party_org_key",
  "same_org_number",
  "strip_org_number_formatting",
  "swedish_number_kind",
  "to_redovisare12",
]
