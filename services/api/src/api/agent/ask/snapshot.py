"""A compact, always-on grounding block for the single-call assistant (port of src/lib/agent/ask/snapshot.ts).

It lets a model that calls no tools still answer the standing-status questions: the company's profile, the deadlines that need
attention and its räkenskapsår. It deliberately carries no figures, which come from the read tools. Every part is best-effort:
a failing query drops that line, never the answer."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.composer.employee_facts import EmployeeCount, EmployeeFacts, EmployeeVerdict, EmployerFact, load_active_employee_count, resolve_employee_facts
from api.agent.fiscal_years import load_fiscal_year_inventory, render_fiscal_year_inventory
from api.deadlines import status_engine
from api.reconciliation import db


def _accounting_method_label(method: str | None) -> str | None:
  if not method:
    return None
  lowered = method.lower()
  if "cash" in lowered or "kontant" in lowered:
    return "kontantmetod"
  if "accrual" in lowered or "faktura" in lowered:
    return "fakturametod"
  return method


def _salary_part(verdict: EmployeeVerdict) -> str | None:
  """The salary part of the status line, or None when nothing is known. pays_salaries is false on every company that never
  opened its settings form, so only an attested negative says "betalar inte löner"."""
  match verdict:
    case EmployeeCount(count=count):
      return f"betalar löner ({count} {'anställd' if count == 1 else 'anställda'})"
    case EmployerFact(is_employer=is_employer):
      return "betalar löner" if is_employer else "betalar inte löner"
    case _:
      return None


async def _status_lines(session: AsyncSession, company_id: UUID) -> list[str]:
  row = await db.one(
    session,
    """
      SELECT vat_registered, moms_period, accounting_method, defer_invoice_booking, pays_salaries, employer_registered
        FROM company_settings WHERE company_id = :c
    """,
    {"c": company_id},
  )
  if row is None:
    return []
  parts: list[str] = []
  if row["vat_registered"]:
    parts.append(f"momsregistrerad{f' (momsperiod: {row["moms_period"]})' if row['moms_period'] else ''}")
  else:
    parts.append("ej momsregistrerad")
  method = _accounting_method_label(row["accounting_method"])
  if method:
    parts.append(f"bokföringsmetod: {method}")
  # Without this a sent invoice with no verifikat read as a fault to the assistant.
  if method == "fakturametod" and row["defer_invoice_booking"]:
    parts.append(
      "fakturor bokförs i ett separat steg: en skickad kundfaktura eller registrerad leverantörsfaktura har inget verifikat förrän någon "
      + "trycker Bokför på fakturan"
    )
  salary = _salary_part(
    resolve_employee_facts(
      EmployeeFacts(
        active_employees=await load_active_employee_count(session, company_id),
        employer_registered=row["employer_registered"],
        pays_salaries=row["pays_salaries"],
      )
    )
  )
  if salary:
    parts.append(salary)
  return [
    f"Status: {', '.join(parts)}.",
    "Grunduppgifterna ovan ändras under Inställningar → Bokföring → Moms och skatt (moms), Inställningar → Bokföring → Löner (löner) och "
    + "Inställningar → Bokföring (bokföringsmetod).",
  ]


async def _deadline_lines(session: AsyncSession, company_id: UUID) -> list[str]:
  attention = await status_engine.get_deadlines_needing_attention(session, company_id)
  soon = [*attention.overdue, *attention.action_needed][:6]
  return [f"Deadlines som behöver åtgärd: {'; '.join(f'{d["title"]} ({d["due_date"]})' for d in soon)}."] if soon else []


async def build_assistant_snapshot(session: AsyncSession, company_id: UUID) -> str:
  lines: list[str] = []
  for part in (_status_lines, _deadline_lines):
    try:
      async with session.begin_nested():
        lines.extend(await part(session, company_id))
    except Exception:
      continue
  fiscal_year_line = render_fiscal_year_inventory(await load_fiscal_year_inventory(session, company_id))
  if fiscal_year_line:
    lines.append(fiscal_year_line)
  return "\n".join(lines)
