"""Fix a salary run's payslip sections the first time its payslips go to employees (port of
src/lib/salary/payslips/section-snapshot.ts, ported early by salary.api.01).

A payslip handed out keeps the content it had (BFL 7 kap. 1 §): the first employee-facing issue of an issuable run
writes the effective sections onto the run, once, and later employee copies render from them. Only a caller who may
write the run issues it. Write-once twice over: the update matches only a run without a snapshot, and the trigger
salary_runs_payslip_sections_write_once refuses any change once set.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.salary.payslips.build_payslip_data import issued_payslip_sections, payslip_sections_for
from api.salary.rows import attempt, json_row

PAYSLIP_ISSUABLE_STATUSES = ("approved", "paid", "booked")

_SNAPSHOT_COLUMNS = ("payslip_sections_issued_at", "payslip_show_employer_cost", "payslip_show_breakdown")


@dataclass
class IssuePayslipSectionsOutcome:
  ok: bool
  snapshot: dict[str, Any] = field(default_factory=dict)
  error: Any = None


def is_payslip_issuable_status(status: str) -> bool:
  return status in PAYSLIP_ISSUABLE_STATUSES


def _snapshot_of(run: dict[str, Any]) -> dict[str, Any]:
  return {k: run.get(k) for k in _SNAPSHOT_COLUMNS}


def payslip_section_snapshot_row(settings: dict[str, Any] | None, issued_at: str) -> dict[str, Any]:
  sections = payslip_sections_for({"kind": "employee", "settings": settings})
  return {"payslip_sections_issued_at": issued_at, "payslip_show_employer_cost": sections["employerCost"], "payslip_show_breakdown": sections["breakdown"]}


def _now_iso() -> str:
  now = datetime.now(UTC)
  return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


async def issue_payslip_sections(
  session: AsyncSession, *, company_id: Any, run: dict[str, Any], settings: dict[str, Any] | None
) -> IssuePayslipSectionsOutcome:
  """The snapshot to render from: the stored one (already issued), the empty one (not issuable, nothing written),
  else the sections from `settings`, written now. The caller has established that the requester may write the run."""
  if issued_payslip_sections(run):
    return IssuePayslipSectionsOutcome(ok=True, snapshot=_snapshot_of(run))
  if not is_payslip_issuable_status(run.get("status") or ""):
    return IssuePayslipSectionsOutcome(ok=True, snapshot=_snapshot_of({}))

  row = payslip_section_snapshot_row(settings, _now_iso())
  written = await attempt(
    session,
    """
      UPDATE salary_runs SET payslip_sections_issued_at = CAST(CAST(:at AS text) AS timestamptz), payslip_show_employer_cost = :ec,
             payslip_show_breakdown = :bd
      WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c AND payslip_sections_issued_at IS NULL
      RETURNING payslip_sections_issued_at, payslip_show_employer_cost, payslip_show_breakdown
    """,
    {
      "at": row["payslip_sections_issued_at"],
      "ec": row["payslip_show_employer_cost"],
      "bd": row["payslip_show_breakdown"],
      "id": str(run["id"]),
      "c": company_id,
    },
  )
  if written.error is not None:
    return IssuePayslipSectionsOutcome(ok=False, error=written.error)
  if written.rows:
    return IssuePayslipSectionsOutcome(ok=True, snapshot=_snapshot_of(json_row(written.rows[0])))

  # Nothing matched: another request issued the run first. Render what that issue stored.
  current = await attempt(
    session,
    "SELECT payslip_sections_issued_at, payslip_show_employer_cost, payslip_show_breakdown FROM salary_runs "
    + "WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"id": str(run["id"]), "c": company_id},
  )
  if current.error is not None:
    return IssuePayslipSectionsOutcome(ok=False, error=current.error)
  stored = json_row(current.rows[0]) if current.rows else None
  if not stored or not issued_payslip_sections(stored):
    return IssuePayslipSectionsOutcome(ok=False, error=RuntimeError("payslip section snapshot missing after issue"))
  return IssuePayslipSectionsOutcome(ok=True, snapshot=_snapshot_of(stored))
