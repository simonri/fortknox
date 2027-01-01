"""The Att göra rows a connected AI client can clear over MCP (port of src/lib/worklist/ai-task.ts; the pages, labels and the Klart step's
open rule are rendering only and live in apps/web/src/lib/worklist/ai-task.ts)."""

from collections.abc import Mapping
from typing import Final, TypedDict


class AiTask(TypedDict):
  category: str
  count: int


# In render order. Left out: what no agent can clear, the staged operations (a person approves) and the Betala rows (bank transfers).
AI_TASK_ORDER: Final = (
  "book_transaction",
  "book_skattekonto",
  "inbox_document",
  "supplier_invoice_approval",
  "verifikat_missing_document",
  "deadline_action",
  "overdue_invoice",
  "reconciliation_due",
)


def list_ai_tasks(counts: Mapping[str, int]) -> list[AiTask]:
  """listAiTasks: every such row with something on it, in render order."""
  return [{"category": category, "count": counts[category]} for category in AI_TASK_ORDER if counts.get(category, 0) > 0]
