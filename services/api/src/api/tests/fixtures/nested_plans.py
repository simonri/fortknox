"""The plans a function body really gets: the port of Accounted's tests/pg/nested-plans.ts.

auto_explain reports every statement a call runs, a SQL or plpgsql function's own statements included, to the client
as NOTICEs. Accounted's supabase/postgres image preloaded it; the pgvector image does not, so the session LOADs it
(the test login is a superuser). Accounted ran the call as the `authenticated` role with JWT claims; Fortknox has no
API roles or RLS (PLAN 4.1 step 4), so the call runs under `as_user()`, the app.* context the functions read.
"""

import json
from collections.abc import Awaitable, Callable
from typing import Any, NotRequired, TypedDict
from uuid import UUID

from api.tests.fixtures.pg import as_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

PlanNode = TypedDict(
  "PlanNode",
  {
    "Node Type": str,
    "Relation Name": NotRequired[str],
    "Parent Relationship": NotRequired[str],
    "Index Cond": NotRequired[str],
    "Recheck Cond": NotRequired[str],
    "Filter": NotRequired[str],
    "Plans": NotRequired[list["PlanNode"]],
  },
)
"""One node of an EXPLAIN (FORMAT JSON) plan, with the keys the pg tests read."""


class NestedPlan(TypedDict):
  query: str
  plan: PlanNode


class Scan(TypedDict):
  node_type: str
  under_join: bool


_SETTINGS = ("log_min_duration = 0", "log_nested_statements = on", "log_format = json", "log_level = notice")


async def statement_plans(session: AsyncSession, work: Callable[[], Awaitable[Any]]) -> list[NestedPlan]:
  """The plans of the statements `work` runs on the session. Runs in a savepoint that is rolled back, so neither the
  work nor the auto_explain settings outlive it."""
  connection = await session.connection()
  driver = (await connection.get_raw_connection()).driver_connection
  assert driver is not None
  notices: list[str] = []

  def on_notice(_conn: Any, message: Any) -> None:
    if message.message:
      notices.append(message.message)

  driver.add_log_listener(on_notice)
  savepoint = await session.begin_nested()
  try:
    await session.execute(text("LOAD 'auto_explain'"))
    for setting in _SETTINGS:
      await session.execute(text(f"SET LOCAL auto_explain.{setting}"))
    await work()
  finally:
    await savepoint.rollback()
    driver.remove_log_listener(on_notice)
  plans: list[NestedPlan] = []
  for message in notices:
    if "{" not in message:
      continue
    explained = json.loads(message[message.index("{") :])
    plans.append({"query": explained["Query Text"], "plan": explained["Plan"]})
  return plans


async def nested_plans(
  session: AsyncSession, user_id: UUID, sql: str, params: dict[str, Any] | None = None, *, company_id: UUID | None = None
) -> list[NestedPlan]:
  """The plans of the statements `sql` runs as `user_id`, its functions' own statements included: a generic plan,
  sized for an average company, which EXPLAIN of the call hides."""

  async def call() -> None:
    async with as_user(session, user_id, company_id):
      await session.execute(text(sql), params or {})

  return await statement_plans(session, call)


def main_tree_scans(node: PlanNode, relation: str, under_join: bool = False) -> list[Scan]:
  """The scans of `relation` in the statement's own tree (not inside a SubPlan, an InitPlan or a CTE), each with whether
  a join sits above it. A scan under a join is the outer or inner side of that join: when the other side is a view or a
  CTE, a generic plan may run it again for every row."""
  relationship = node.get("Parent Relationship")
  if relationship in ("SubPlan", "InitPlan"):
    return []
  own: list[Scan] = [{"node_type": node["Node Type"], "under_join": under_join}] if node.get("Relation Name") == relation else []
  is_join = node["Node Type"] == "Nested Loop" or node["Node Type"].endswith("Join")
  return own + [scan for child in node.get("Plans", []) for scan in main_tree_scans(child, relation, under_join or is_join)]
