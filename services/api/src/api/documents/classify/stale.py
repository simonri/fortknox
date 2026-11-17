"""Re-queue model verdicts the current rules might change (port of src/lib/documents/classify/stale.ts)."""

from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.documents import service as documents_service
from api.documents.classify.rules import CLASSIFY_RULES, is_stale_verdict

log = create_logger("documents/classify/stale")


@dataclass(slots=True)
class StaleRequeueSummary:
  # Stale verdicts the query returned before the guards.
  candidates: int = 0
  # Classify jobs queued this run.
  queued: int = 0
  # Left out: a classify job already queued, running or failed, or the document has no pages to read.
  skipped: int = 0

  def to_dict(self) -> dict[str, int]:
    return {"candidates": self.candidates, "queued": self.queued, "skipped": self.skipped}


async def requeue_stale_verdicts(session: AsyncSession, limit: int) -> StaleRequeueSummary:
  """Queues a classify job for model verdicts the current rules might change (CLASSIFY_RULES), at most `limit` per
  call so the spend per run is known (one cheap model call per document). A document whose classify job is queued,
  running or failed is left alone: the failed one until someone looks at it, so a document the model cannot type
  never costs a call every run. A document with no pages is left alone too: there is nothing to re-read, and the
  verdict would stay stale forever."""
  summary = StaleRequeueSummary()
  if limit <= 0:
    return summary
  # One query per rule change, each with its own cut-off, oldest verdicts first: the ones furthest behind the rules
  # go first, and a change whose verdicts are all current never hides another change's stale ones.
  rows: list[dict[str, Any]] = []
  for change in CLASSIFY_RULES.changed:
    try:
      result = await session.execute(
        text("""
          SELECT document_id, company_id, doc_type, rules_version, created_at
          FROM document_classifications
          WHERE is_current = true AND decided_by = 'model' AND doc_type = ANY(CAST(:types AS text[]))
            AND ((rules_version IS NULL AND created_at < CAST(CAST(:since AS text) AS timestamptz)) OR rules_version <> :version)
          ORDER BY created_at ASC
          LIMIT :n
        """),
        {"types": list(change.types), "since": change.since, "version": CLASSIFY_RULES.version, "n": limit * 2},
      )
    except Exception as e:
      raise RuntimeError(f"stale verdicts fetch failed: {e}") from e
    rows += [r for r in (dict(m) for m in result.mappings()) if is_stale_verdict(r)]
  summary.candidates = len(rows)
  if not rows:
    return summary

  ids = [str(r["document_id"]) for r in rows]
  try:
    jobs = (
      await session.execute(
        text("SELECT document_id, status FROM document_jobs WHERE document_id = ANY(CAST(:ids AS uuid[])) AND kind = 'classify'"), {"ids": ids}
      )
    ).all()
  except Exception as e:
    raise RuntimeError(f"stale verdicts jobs fetch failed: {e}") from e
  try:
    docs = (
      await session.execute(text("SELECT id, pages_read_at, admission_state FROM document_attachments WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": ids})
    ).all()
  except Exception as e:
    raise RuntimeError(f"stale verdicts documents fetch failed: {e}") from e
  busy = {str(j.document_id) for j in jobs if j.status in ("queued", "running", "failed")}
  readable = {str(d.id) for d in docs if d.pages_read_at and d.admission_state in ("admitted", "held")}

  for row in rows:
    if summary.queued >= limit:
      break
    document_id = str(row["document_id"])
    if document_id in busy or document_id not in readable:
      summary.skipped += 1
      continue
    try:
      if await documents_service.enqueue_document_job(session, str(row["company_id"]), document_id, "classify"):
        summary.queued += 1
      else:
        summary.skipped += 1
    except Exception as e:
      summary.skipped += 1
      log.warn("stale verdict not queued", {"doc": document_id, "reason": str(e)})
  return summary
