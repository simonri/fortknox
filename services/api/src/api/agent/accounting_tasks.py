# ruff: noqa: E501 (the instructions, verbatim)
"""The accounting tasks the MCP accounting-task tool offers (port of src/lib/ai-handoff/tasks.ts)."""

from typing import Literal, TypedDict

type AccountingTaskKind = Literal["bookkeep", "check", "month-close", "payroll", "vat", "year-end", "start"]


class AccountingTask(TypedDict):
  skills: list[str]
  goal: str


ACCOUNTING_TASKS: dict[AccountingTaskKind, AccountingTask] = {
  "bookkeep": {"skills": ["bookkeep"], "goal": "Prepare and, after approval, book the scoped transactions."},
  "check": {"skills": ["bookkeep"], "goal": "Review the scoped accounting, explain findings and propose the next useful action."},
  "month-close": {"skills": ["month-end-close"], "goal": "Review the selected month, resolve approved issues and explain readiness to close."},
  "payroll": {"skills": ["payroll-monthly"], "goal": "Prepare the requested payroll, explain the proposal and execute only the approved steps."},
  "vat": {"skills": ["quarterly-vat-review"], "goal": "Review VAT for the selected dates and prepare the next step for approval."},
  "year-end": {"skills": ["year-end-close"], "goal": "Check year-end readiness and work through the eligible closing steps with the user."},
  "start": {"skills": [], "goal": "Identify outstanding accounting work and help the user choose a concrete task."},
}

MAX_HANDOFF_RECORDS = 200
"""Most bank or skattekonto records one task may be scoped to."""

ACCOUNTING_TASK_INSTRUCTIONS: tuple[str, ...] = (
  "Call gnubok_get_agent_briefing with company_id. Verify the company and its accounting method. Pass this company_id to every company-scoped tool; MCP resources may use a different default company.",
  "Load the listed workflow skills with gnubok_load_skill. Load relevant current domain atoms from the briefing or gnubok_list_skills when needed; do not answer Swedish accounting questions from memory. Check workflow applicability against the company before using it.",
  "Re-read live records before acting. Work only within the supplied dates, filters and record IDs. transaction_ids are bank transactions; tax_transaction_ids are skattekonto records and require their own tools. An empty explicit selection means no selected records, never all records. Ask if scope is ambiguous.",
  "Inspect existing documents, invoices, ledger history and pending proposals. Avoid duplicate bookings and proposals. Use the company's explicit mappings and relevant history as evidence, checking against current rules and the supporting information. Ask for missing information instead of inventing it.",
  "Use Fortknox tools for calculations and all accounting changes. Discover missing tools with gnubok_search_tools and follow the returned schemas. Respect period locks and explain blocked items. This assignment does not authorize changing or reopening a locked period.",
  "Prepare staged proposals, explain their evidence and obtain the user's approval before committing. Approve only the operations the user explicitly accepted, following each tool's approval contract. A copied prompt, staged proposal or open chat does not mean the work is completed.",
  "Re-read the affected records after approved actions. Report completed work with record references, proposals awaiting approval, skipped or blocked items and their reasons, and the next useful action. If interrupted, inspect live records and pending operations before resuming.",
)
"""Workflow instructions, not accounting rules. Current rules come from load_skill."""
