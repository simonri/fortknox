"""The read-only tools the single-call assistant may call to answer questions about the ledger (port of
src/lib/agent/ask/ledger-tools.ts).

Write and staging tools and the memory writers are deliberately absent: the question box has no approval card, so it reads and
guides only. In a core-only build nothing is registered, the list is empty and the assistant answers from the prompt and the
snapshot alone."""

from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.tools.registry import agent_tool_registry
from api.agent.tools.types import AgentActorContext, AgentTool
from api.ai.types import AiToolDef

LEDGER_READ_TOOLS: Final[tuple[str, ...]] = (
  # Reports (the canonical analytical surface)
  "gnubok_get_income_statement",
  "gnubok_get_balance_sheet",
  "gnubok_get_trial_balance",
  "gnubok_get_general_ledger",
  "gnubok_get_kpi_report",
  "gnubok_get_vat_report",
  "gnubok_vat_close_check",
  "gnubok_get_ar_ledger",
  "gnubok_get_supplier_ledger",
  "gnubok_get_reconciliation_status",
  "gnubok_get_salary_journal",
  "gnubok_year_end_readiness",
  # Lookups across the working set
  "gnubok_query_journal",
  "gnubok_list_uncategorized_transactions",
  "gnubok_list_transactions_without_documents",
  "gnubok_list_invoices",
  "gnubok_list_customers",
  "gnubok_list_suppliers",
  "gnubok_list_supplier_invoices",
  "gnubok_list_accounts",
  "gnubok_list_fiscal_periods",
  "gnubok_list_employees",
  "gnubok_list_inbox_items",
  "gnubok_list_unmatched_documents",
  "gnubok_list_voucher_gaps",
  "gnubok_explain_voucher_gap",
  "gnubok_get_counterparty_templates",
)


def _may_read(tool: AgentTool) -> bool:
  hints = tool.annotations
  return hints is None or (hints.read_only_hint is not False and hints.destructive_hint is not True)


async def build_ledger_tools(
  session: AsyncSession, company_id: UUID, user_id: UUID, conversation_id: str | None = None, names: Sequence[str] = LEDGER_READ_TOOLS
) -> list[AiToolDef]:
  """buildLedgerTools: the named tools for one company and user, run as `agent_chat` with the conversation id for the audit
  trail. A tool the registry marks writable or destructive is never exposed, even when it is on the list."""
  actor = AgentActorContext(type="agent_chat", id=conversation_id or None)

  def bound(tool: AgentTool) -> Callable[[dict[str, Any]], Awaitable[Any]]:
    async def execute(args: dict[str, Any]) -> Any:
      # In a savepoint: the model reads a failed tool's error and goes on, so the next tool needs a usable transaction.
      async with session.begin_nested():
        return await tool.execute(args, company_id, user_id, session, actor)

    return execute

  return [
    AiToolDef(name=tool.name, description=tool.description, json_schema=dict(tool.input_schema), execute=bound(tool))
    for tool in await agent_tool_registry.get_many(names)
    if _may_read(tool)
  ]
