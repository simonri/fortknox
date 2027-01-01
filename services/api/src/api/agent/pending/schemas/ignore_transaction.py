"""The params of a staged ignore_transaction (port of src/lib/pending-operations/schemas/ignore-transaction.ts). Ignoring writes no
verifikat: it flips is_ignored, so a row that is no affärshändelse leaves the lists of what to book. Exactly one of a bank row, a
skattekonto row (crm#1178) and a bulk selection (crm#1647: the ids resolved at staging, with the selection they came from)."""

from typing import Annotated

from api.common.zod import OMIT, RefineCtx, ZBool, ZodModel, ZString, max_len, min_len, regex, uuid, zod_refine
from api.transactions.bulk_ignore import BULK_IGNORE_MAX_ROWS

type _Uuid = Annotated[ZString, uuid()]


class IgnoreTransactionParamsSchema(ZodModel):
  transaction_id: _Uuid = OMIT
  skattekonto_transaction_id: _Uuid = OMIT
  transaction_ids: Annotated[list[_Uuid], min_len(1), max_len(BULK_IGNORE_MAX_ROWS)] = OMIT
  cash_account_id: _Uuid = OMIT
  before_date: Annotated[ZString, regex(r"^\d{4}-\d{2}-\d{2}$")] = OMIT
  # True: ignore; False: restore a previously ignored row.
  ignored: ZBool = True

  @zod_refine
  def _one_target(self) -> None:
    ctx = RefineCtx()
    if sum(bool(given) for given in (self.transaction_id, self.skattekonto_transaction_id, self.transaction_ids)) != 1:
      ctx.add("exactly one of transaction_id, skattekonto_transaction_id or transaction_ids is required", ["transaction_id"])
    if self.transaction_ids and not (self.cash_account_id and self.before_date):
      ctx.add("transaction_ids needs the cash_account_id and before_date they were selected by", ["transaction_ids"])
    ctx.done()
