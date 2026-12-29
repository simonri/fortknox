"""What a completed SIE import teaches the company (port of src/lib/import/sie-import-learning.ts): prior years whose result
was never moved to equity, told in the import's result; and, once after completion, counterparty templates from the voucher
history and suggested parties. None of it can fail the import: every error is logged here."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import db_message
from api.bookkeeping.counterparty_templates import populate_templates_from_sie_vouchers
from api.common.format import format_currency
from api.parties.suggest import suggest_parties_for_company
from api.reports import imbalance_diagnosis
from api.sie.job_contract import now_ms
from api.sie.notices import ImportNotice, make_notice

log = structlog.get_logger("sie-import-learning")


@dataclass(slots=True)
class UntransferredDiagnosis:
  results: list[dict[str, Any]] = field(default_factory=list)
  warnings: list[str] = field(default_factory=list)
  notices: list[ImportNotice] = field(default_factory=list)


def _sek(amount: Any) -> str:
  return format_currency(amount, "SEK", minimum_fraction_digits=2)


async def diagnose_untransferred_results(session: AsyncSession, company_id: UUID, before_period_start: str | None) -> UntransferredDiagnosis:
  """diagnoseUntransferredResults: the untransferred results before the imported year, the only ones that reach its opening
  balance (#2462). Read from the ledger, not the file, so a gap left by separate per-year imports counts too."""
  try:
    async with session.begin_nested():
      results = await imbalance_diagnosis.find_untransferred_results(session, company_id, before_period_start=before_period_start)
  except Exception as error:
    log.warning("untransferred-results check failed; the import is unaffected", companyId=str(company_id), message=db_message(error))
    return UntransferredDiagnosis()
  return UntransferredDiagnosis(
    results,
    [
      f"Resultatet för {found['period_name']} ({_sek(found['pl_net'])}) har inte förts om till eget kapital i det året. "
      + "Året efter öppnar ändå med resultatet i eget kapital."
      for found in results
    ],
    [make_notice("sie_untransferred_result", "notice", {"period": found["period_name"], "amount": _sek(found["pl_net"])}) for found in results],
  )


def vouchers_for_learning(vouchers: Sequence[Mapping[str, Any]], mappings: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """vouchersForLearning: the file's vouchers on the company's accounts, which are what a template names. A voucher with a
  line on an unmapped account was not imported and teaches nothing."""
  target = {mapping["sourceAccount"]: mapping["targetAccount"] for mapping in mappings if mapping["targetAccount"]}
  return [
    {**voucher, "lines": [{**line, "account": target[line["account"]]} for line in voucher["lines"]]}
    for voucher in vouchers
    if all(line["account"] in target for line in voucher["lines"])
  ]


async def learn_from_completed_sie_import(
  session: AsyncSession, job: Mapping[str, Any], vouchers: Sequence[Mapping[str, Any]], deadline: float | None = None
) -> dict[str, Any]:
  """learnFromCompletedSIEImport: `{templates, parties, skipped?}`; never raises. The templates always run: the vouchers
  exist only in the run that completed the job. The party suggestions are not started after `deadline` (epoch ms): they
  read the ledger, so POST /api/parties/suggest can make them later, but nothing does so by itself."""
  if job["job_state"] != "completed" or (job.get("job_kind") or "import") != "import":
    return {"templates": None, "parties": None, "skipped": "not_a_completed_import"}
  if not vouchers:
    return {"templates": None, "parties": None, "skipped": "no_vouchers"}
  company_id, about = UUID(str(job["company_id"])), {"companyId": str(job["company_id"]), "importId": str(job["id"])}

  templates: int | None = None
  try:
    async with session.begin_nested():
      templates = await populate_templates_from_sie_vouchers(session, company_id, vouchers)
  except Exception as error:
    log.warning("counterparty templates were not learned from the SIE import; the import is unaffected", **about, message=db_message(error))
  await session.commit()

  parties: dict[str, int] | None = None
  if deadline is not None and now_ms() >= deadline:
    log.error("parties were not suggested after the SIE import: the run was out of time", alert=True, **about)
  else:
    try:
      async with session.begin_nested():
        parties = await suggest_parties_for_company(session, company_id, job["execution_actor_id"] or job["user_id"])
    except Exception as error:
      log.warning("parties were not suggested after the SIE import; the import is unaffected", **about, message=db_message(error))
    await session.commit()

  created, attached = (parties.get(key) if parties else None for key in ("created", "attached"))
  log.info("SIE import learning", **about, templates=templates, partiesCreated=created, partiesAttached=attached)
  return {"templates": templates, "parties": parties}
