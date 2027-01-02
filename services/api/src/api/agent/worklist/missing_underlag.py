"""What the "Verifikat utan underlag" row can say about the work behind it (port of src/lib/worklist/missing-underlag.ts).

The errand is derived, never stored: which of a handful of places a receipt has to be fetched from follows from the purchase descriptor.
The agent's sentence per verifikat and this summary come out of the same classifier (api.expenses.receipt_hunt.agent_worklist), so they
cannot drift apart."""

from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any, Final, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.worklist.failed_reads import error_reason
from api.bookkeeping.verifikat_without_documents import verifikat_without_documents
from api.common.logger import create_logger
from api.expenses.receipt_hunt.agent_worklist import NextStepKind, next_step_kind
from api.expenses.receipt_hunt.company_portals import CompanyPortal
from api.expenses.receipt_hunt.company_portals_read import read_company_portals

log = create_logger("worklist/missing-underlag")

# One page is enough: the rows come back largest amount first, and the line says what the biggest ones need.
MISSING_UNDERLAG_SAMPLE: Final = 25


class TopErrand(TypedDict):
  kind: NextStepKind
  count: int


class MissingUnderlagSample(TypedDict):
  """`total` is counted over the full set, `sampled` is how many rows were classified, `top` the most common errand among them."""

  total: int
  sampled: int
  top: TopErrand | None


async def list_missing_underlag_sample(session: AsyncSession, company_id: UUID | str) -> MissingUnderlagSample:
  """listMissingUnderlagSample: the read the count makes, asked for a real page. Its total is the same either way, so a caller passes the
  result to get_worklist_counts as `missing_underlag` and the read is made once. Nothing when it cannot be read."""
  try:
    async with session.begin_nested():
      page = await verifikat_without_documents(session, company_id, limit=MISSING_UNDERLAG_SAMPLE, offset=0)
      portals = await read_company_portals(session, company_id)
    if not page["ok"]:
      raise RuntimeError(page["code"])
    return summarise_missing_underlag(page["total_count"], page["verifikat"], portals)
  except Exception as error:
    log.error("missing underlag sample failed", {"companyId": str(company_id), "reason": error_reason(error)["reason"]})  # noqa: TRY400
    return {"total": 0, "sampled": 0, "top": None}


def summarise_missing_underlag(total: int, rows: Sequence[Mapping[str, Any]], company_portals: Sequence[CompanyPortal] = ()) -> MissingUnderlagSample:
  """summariseMissingUnderlag. The agent also reads each verifikat's lines, which this does not: a row that bought nothing counts here
  under its words, usually as mail. The line is therefore never more specific than the agent's sentence. A tie goes to the errand seen
  first, the one with the larger amount."""
  if total == 0 or not rows:
    return {"total": total, "sampled": 0, "top": None}
  tally = Counter(next_step_kind(row["description"], company_portals, None, row.get("source_type")) for row in rows)
  [(kind, count)] = tally.most_common(1)
  return {"total": total, "sampled": len(rows), "top": {"kind": kind, "count": count}}
