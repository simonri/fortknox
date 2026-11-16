"""The request schemas the account routes declare inline (the rest are lib/api/schemas.ts's, in api.common.api_schemas)."""

from typing import Annotated, Literal

from pydantic import Field

from api.common.zod import OMIT, ZBool, ZCoerceInt, ZodModel, ZString, gte, lte, max_len, min_len


class AccountListQuerySchema(ZodModel):
  """GET /bookkeeping/accounts: `?class=1..8&active=true|false`."""

  account_class: Annotated[ZCoerceInt, gte(1), lte(8)] = Field(default=OMIT, alias="class")
  active: Literal["true", "false"] = OMIT


type _AccountNumbers = Annotated[list[Annotated[ZString, min_len(1), max_len(10)]], min_len(1), max_len(2000)]


class ActivateAccountsSchema(ZodModel):
  """POST /bookkeeping/accounts/activate: strings that are not BAS numbers are reported, not refused."""

  account_numbers: _AccountNumbers


class DeactivateAccountsSchema(ZodModel):
  """POST /bookkeeping/accounts/deactivate."""

  account_numbers: _AccountNumbers
  include_used: ZBool = False
