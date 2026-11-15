"""Zod primitives built from the shared rules (port of lib/invariants/zod.ts, ported early by platform.api.02).

orgNumberSchema needs isValidOrgNumber (bankgiro/luhn, purchasing) and goes with platform.api.06.
"""

from typing import Annotated

from api.common.invariants.account_number import ACCOUNT_NUMBER_MESSAGE, ACCOUNT_NUMBER_RE
from api.common.invariants.fiscal_year import FISCAL_YEAR_MESSAGE, FISCAL_YEAR_RE
from api.common.invariants.iso_date import ISO_DATE_MESSAGE, ISO_DATE_RE, SANE_DATE_MESSAGE, is_sane_date_string
from api.common.zod import ZString, refine, regex

type AccountNumberSchema = Annotated[ZString, regex(ACCOUNT_NUMBER_RE, ACCOUNT_NUMBER_MESSAGE)]
type IsoDateSchema = Annotated[ZString, regex(ISO_DATE_RE, ISO_DATE_MESSAGE)]
type SaneIsoDateSchema = Annotated[ZString, refine(is_sane_date_string, SANE_DATE_MESSAGE)]
type FiscalYearSchema = Annotated[ZString, regex(FISCAL_YEAR_RE, FISCAL_YEAR_MESSAGE)]
