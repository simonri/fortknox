"""What the tests of the assistant's intents share."""

import json
from pathlib import Path
from typing import Any

from api.agent.intents.types import AgentIntent, CaptureContext, PromptTemplateInput
from api.common.format import intl_decimal
from api.tests.fixtures.pg import Seeded
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SV: dict[str, Any] = json.loads((Path(__file__).resolve().parents[6] / "apps/web/src/messages/sv.json").read_text(encoding="utf-8"))

# The real menu paths to the pages the prompts name (svMenuPath in Accounted; the web's navigation draws them).
INCOMING = f"{SV['nav']['arkiv']} → {SV['nav']['v3_incoming']}"
_ACCOUNTING_SETTINGS = f"{SV['nav']['settings']} → {SV['settings_nav']['group_accounting']}"
FISCAL_YEARS = f"{_ACCOUNTING_SETTINGS} → {SV['settings_nav']['fiscal_years']}"
BOOKKEEPING_SETTINGS = f"{_ACCOUNTING_SETTINGS} → {SV['settings_nav']['bookkeeping']}"

sv = intl_decimal


async def capture(intent: AgentIntent, session: AsyncSession, tenant: Seeded, **args: Any) -> Any:
  return await intent.capture(args, CaptureContext(session, tenant.user_id, tenant.company_id))


def prompt(intent: AgentIntent, captured: Any) -> str:
  return intent.prompt_template(PromptTemplateInput(captured, None, []))


async def make_unreadable(session: AsyncSession, table: str, column: str) -> None:
  """Every read of the column fails from here to the end of the test's transaction."""
  await session.execute(text(f"ALTER TABLE {table} RENAME COLUMN {column} TO unreadable"))
