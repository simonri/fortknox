"""One company's nightly lint (port of src/lib/arkiv/lint/run.ts): runs every check, files new findings, refreshes the ones
still true, closes the ones that went away, and recomputes the autonomy level per document type from the audits of the last
90 days."""

from collections.abc import Sequence
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.arkiv import repository
from api.arkiv.facts.derive_company import LedgerLine
from api.arkiv.graph.build import months_back_iso
from api.arkiv.lint.autonomy import AUDIT_WINDOW_DAYS, autonomy_level, tally_audits
from api.arkiv.lint.checks import (
  EXPECTATION_RULES,
  SETTINGS_FIELDS,
  AgreementForLint,
  FindingDraft,
  agreement_findings,
  duplicate_documents,
  expected_documents,
  settings_mismatches,
  stuck_documents,
)
from api.arkiv.numbers import now_iso
from api.common.dates import add_days_iso
from api.common.db_error import db_error
from api.common.js_error import js_slice
from api.common.logger import create_logger
from api.documents.repository import Fetched

log = create_logger("arkiv/lint")


class LintSummary(TypedDict):
  findings: int
  opened: int
  closed: int
  autonomy: int


def _rows(fetched: Fetched, step: str) -> list[dict[str, Any]]:
  if fetched.error is not None:
    raise db_error(fetched.error, f"{step} failed")
  return fetched.rows


async def lint_company(session: AsyncSession, company_id: UUID | str, today: str) -> LintSummary:
  facts = _rows(await repository.live_facts(session, company_id, "company", str(company_id), None), "facts fetch")
  settings = _rows(await repository.lint_settings(session, company_id, SETTINGS_FIELDS), "settings fetch")
  agreements = [AgreementForLint(**a) for a in _rows(await repository.agreements_to_lint(session, company_id), "agreements fetch")]
  contents = _rows(await repository.document_contents(session, company_id), "classifications fetch")
  jobs = _rows(await repository.failed_document_jobs(session, company_id), "jobs fetch")
  drafts = [
    *settings_mismatches(facts, settings[0] if settings else {}),
    *agreement_findings(agreements, today),
    *duplicate_documents(contents),
    *stuck_documents([j for j in jobs if j["attempts"] >= j["max_attempts"]]),
    *expected_documents(await _ledger_lines(session, company_id, today), agreements, today),
  ]
  opened, closed = await _file_findings(session, company_id, drafts)
  autonomy = await compute_autonomy(session, company_id, today)
  return {"findings": len(drafts), "opened": opened, "closed": closed, "autonomy": autonomy}


async def _ledger_lines(session: AsyncSession, company_id: UUID | str, today: str) -> list[LedgerLine]:
  """The lines the expectation rules read: cost accounts twelve months back, balance accounts from the first posting, because
  a standing balance is evidence whether or not it moved this year."""
  cost = [r for rule in EXPECTATION_RULES for r in rule.cost]
  balance = [r for rule in EXPECTATION_RULES for r in rule.balance]
  read = await repository.expectation_lines(session, company_id, cost=cost, since=months_back_iso(today, 12), balance=balance)
  return [LedgerLine(**line) for line in _rows(read, "ledger fetch")]


async def _file_findings(session: AsyncSession, company_id: UUID | str, drafts: Sequence[FindingDraft]) -> tuple[int, int]:
  """How many findings opened and closed."""
  existing = {f["key"]: f for f in _rows(await repository.finding_keys(session, company_id), "findings fetch")}
  now = now_iso()
  opened = 0
  for draft in drafts:
    row = existing.get(draft.key)
    if row is None:
      _rows(await repository.insert_finding(session, company_id, draft, now), "finding insert")
      opened += 1
    elif row["status"] == "resolved":
      # A resolved finding that comes back reopens; a dismissed one stays dismissed.
      _rows(await repository.refresh_finding(session, company_id, row["id"], draft, now, reopen=True), "finding reopen")
      opened += 1
    else:
      _rows(await repository.refresh_finding(session, company_id, row["id"], draft, now), "finding update")
  keys = {draft.key for draft in drafts}
  gone = [f["id"] for f in existing.values() if f["status"] == "open" and f["key"] not in keys]
  _rows(await repository.close_gone_findings(session, company_id, gone, now), "finding close")
  return opened, len(gone)


async def compute_autonomy(session: AsyncSession, company_id: UUID | str, today: str) -> int:
  """Writes the company's level per schema type from the audits in the window; answers how many."""
  reviews = _rows(await repository.reviews_since(session, company_id, add_days_iso(today, -AUDIT_WINDOW_DAYS)), "activities fetch")
  tallies = tally_audits(reviews)
  now = now_iso()
  for schema_type, tally in tallies.items():
    saved = await repository.save_autonomy(
      session, company_id, schema_type, level=autonomy_level(tally), audited=tally.audited, changed=tally.changed, computed_at=now
    )
    _rows(saved, "autonomy upsert")
  return len(tallies)


async def lint_companies(session: AsyncSession, company_ids: Sequence[str], today: str) -> dict[str, dict[str, Any]]:
  """Per company its summary, or `{error}` for one whose lint failed: each runs in a savepoint, so a failure keeps none of
  its writes and stops no other company."""
  out: dict[str, dict[str, Any]] = {}
  for company_id in company_ids:
    try:
      async with session.begin_nested():
        out[company_id] = dict(await lint_company(session, company_id, today))
    except Exception as err:
      reason = str(err)
      log.warn("lint failed", {"company": company_id, "reason": reason})
      out[company_id] = {"error": js_slice(reason, 200)}
  return out
