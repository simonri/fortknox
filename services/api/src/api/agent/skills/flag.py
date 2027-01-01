"""The Agenter page's switch (port of src/lib/agent-skills/flag.ts). isOwnItemSegment and isAgentItemPageEnabled, which decide
the pages at /skills/[id], are the browser's: apps/web/src/lib/agent-skills/flag.ts."""

from api.common.zod import js_trim
from api.settings import Environment, settings


def is_agents_page_enabled(company_id: str | None) -> bool:
  """Whether the company sees the Agenter page (/skills). Only the page and its links are gated: the agents work over MCP
  whatever this says.

  AGENTS_PAGE_COMPANY_IDS lists the companies, or is `*` for everyone. Unset hides the page in hosted production and shows it
  everywhere else."""
  raw = js_trim(settings.AGENTS_PAGE_COMPANY_IDS)
  if not raw:
    return settings.ENV != Environment.production or settings.is_self_hosted()
  if raw == "*":
    return True
  return bool(company_id) and company_id in [js_trim(listed) for listed in raw.split(",")]
