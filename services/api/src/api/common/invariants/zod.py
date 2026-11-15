"""Zod primitives built from the shared rules (port of lib/invariants/zod.ts; all but orgNumberSchema ported early
by platform.api.02).

Kept apart from the rules themselves so code that does not validate request bodies imports a rule without the
schema machinery.
"""

from typing import Annotated

from api.common.invariants.account_number import ACCOUNT_NUMBER_MESSAGE, ACCOUNT_NUMBER_RE
from api.common.invariants.fiscal_year import FISCAL_YEAR_MESSAGE, FISCAL_YEAR_RE
from api.common.invariants.iso_date import ISO_DATE_MESSAGE, ISO_DATE_RE, SANE_DATE_MESSAGE, is_sane_date_string
from api.common.invariants.org_number import is_valid_org_number
from api.common.zod import ZString, refine, regex

type AccountNumberSchema = Annotated[ZString, regex(ACCOUNT_NUMBER_RE, ACCOUNT_NUMBER_MESSAGE)]
type IsoDateSchema = Annotated[ZString, regex(ISO_DATE_RE, ISO_DATE_MESSAGE)]
type SaneIsoDateSchema = Annotated[ZString, refine(is_sane_date_string, SANE_DATE_MESSAGE)]
type FiscalYearSchema = Annotated[ZString, regex(FISCAL_YEAR_RE, FISCAL_YEAR_MESSAGE)]

ORG_NUMBER_MESSAGE = "Ogiltigt organisationsnummer (10 eller 12 siffror, giltig kontrollsiffra)"

type OrgNumberSchema = Annotated[ZString, refine(is_valid_org_number, ORG_NUMBER_MESSAGE)]
"""Swedish org number in any accepted input form (10 or 12 digits, spaces or hyphens), Luhn check digit included.
Does not transform: a schema that persists the value calls `normalize_org_number` at the write site."""
