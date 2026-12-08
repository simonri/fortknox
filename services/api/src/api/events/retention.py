"""The two RPCs the nightly event cleanup calls (db_objects python_service), ported here because that cron is their only
caller (src/app/api/events/cleanup/cron/route.ts; EXECUTOR step 3):

- remove_event_personal_details: one batch of events past 30 days loses its personal details.
- rollup_agent_telemetry: whole UTC days of agent telemetry become anonymous daily counts, with its two SQL helpers
  agent_client_family and agent_telemetry_tool_label as SQL fragments (they have no SQL function in Fortknox).

The statements are the plpgsql bodies at the pin, run on the caller's session and transaction.
"""

from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db.statement_timeout import apply_rpc_statement_timeout


class InvalidParameterValue(ValueError):
  """The RPCs' `RAISE EXCEPTION ... USING ERRCODE = 'invalid_parameter_value'`."""

  sqlstate = "22023"


# ── remove_event_personal_details ────────────────────────────────────────────────────────────────────────────────

# The trigger writes data (event_log_append_only): the UPDATE sets personal_details_removed_at and nothing else.
# ARRAY(...) runs the selection once: as an IN subquery a nested loop plan reran it per row, and each rerun skipped
# the rows already updated and took more, past p_limit.
_REMOVE_FROM_EVENT_LOG = text("""
UPDATE event_log e
   SET personal_details_removed_at = now()
 WHERE e.sequence = ANY (ARRAY(
   SELECT x.sequence
     FROM event_log x
    WHERE x.personal_details_removed_at IS NULL
      AND x.event_type NOT LIKE 'mcp.%'
      AND x.event_type NOT LIKE 'agent.%'
      AND x.created_at < now() - interval '30 days'
    ORDER BY x.created_at
    LIMIT :p_limit
      FOR UPDATE SKIP LOCKED
 ))
""")

_REMOVE_FROM_EVENT_OUTBOX = text("""
UPDATE event_outbox o
   SET payload = event_data_without_personal_details(o.payload),
       personal_details_removed_at = now()
 WHERE o.id = ANY (ARRAY(
   SELECT x.id
     FROM event_outbox x
    WHERE x.personal_details_removed_at IS NULL
      AND x.created_at < now() - interval '30 days'
      AND NOT EXISTS (
        SELECT 1 FROM event_deliveries d
         WHERE d.outbox_id = x.id
           AND d.status IN ('pending', 'claimed')
      )
    ORDER BY x.created_at
    LIMIT :p_limit
      FOR UPDATE SKIP LOCKED
 ))
""")


async def remove_event_personal_details(session: AsyncSession, *, p_limit: int) -> int:
  """One batch: up to p_limit event_log business events and p_limit event_outbox rows older than 30 days lose their
  personal details (event_data_without_personal_details). Returns the rows changed; 0 when none is left."""
  if p_limit is None or p_limit < 1 or p_limit > 10000:
    raise InvalidParameterValue("p_limit must be between 1 and 10000")
  log_rows = await session.execute(_REMOVE_FROM_EVENT_LOG, {"p_limit": p_limit})
  outbox_rows = await session.execute(_REMOVE_FROM_EVENT_OUTBOX, {"p_limit": p_limit})
  return (log_rows.rowcount or 0) + (outbox_rows.rowcount or 0)  # type: ignore[attr-defined]


# ── rollup_agent_telemetry ───────────────────────────────────────────────────────────────────────────────────────


def agent_client_family_sql(client: str) -> str:
  """public.agent_client_family(p_client) at the pin, as a SQL expression over `client`."""
  c = f"({client})"
  return f"""(CASE
    WHEN {c} IS NULL OR {c} = '' THEN '(none)'
    WHEN lower({c}) ~ '^claude[-_]?code' THEN 'claude-code'
    WHEN lower({c}) ~ '^claude[-_]?desktop' THEN 'claude-desktop'
    WHEN lower({c}) ~ '^claude' THEN 'claude'
    WHEN lower({c}) ~ '^chatgpt' THEN 'chatgpt'
    WHEN lower({c}) ~ '^codex' THEN 'codex'
    WHEN lower({c}) ~ '^cursor' THEN 'cursor'
    WHEN lower({c}) ~ '^gem[ie]ni' THEN 'gemini'
    WHEN lower({c}) ~ '^grok' THEN 'grok'
    WHEN lower({c}) ~ '^openclaw' THEN 'openclaw'
    WHEN lower({c}) ~ '^opencode' THEN 'opencode'
    WHEN lower({c}) ~ '^accounted-cli' THEN 'accounted-cli'
    WHEN lower({c}) ~ '^(vscode|zed|antigravity|hermes|base44)' THEN substring(lower({c}) FROM '^(vscode|zed|antigravity|hermes|base44)')
    ELSE 'other'
  END)"""


def agent_telemetry_tool_label_sql(tool: str, error_kind: str) -> str:
  """public.agent_telemetry_tool_label(p_tool, p_error_kind) at the pin, as a SQL expression over `tool` and
  `error_kind`."""
  t, k = f"({tool})", f"({error_kind})"
  return f"""(CASE
    WHEN {k} = 'unknown_tool' THEN '(unknown_tool)'
    WHEN {t} IS NULL OR {t} = '' THEN ''
    WHEN {t} ~ '^[a-z][a-z0-9_.]{{0,79}}$' THEN {t}
    ELSE '(other)'
  END)"""


_CLIENT = agent_client_family_sql("e.data->>'client'")
_TOOL = agent_telemetry_tool_label_sql("e.data->>'tool'", "e.data->>'errorKind'")

# The days to roll: whole UTC days from p_since through yesterday, not rolled yet, oldest first.
_ROLLUP_DAYS = text("""
WITH bounds AS (
  SELECT CASE WHEN ((CAST(:p_since AS timestamptz) AT TIME ZONE 'UTC')::date::timestamp AT TIME ZONE 'UTC') < CAST(:p_since AS timestamptz)
              THEN (CAST(:p_since AS timestamptz) AT TIME ZONE 'UTC')::date + 1
              ELSE (CAST(:p_since AS timestamptz) AT TIME ZONE 'UTC')::date END AS first_day,
         (now() AT TIME ZONE 'UTC')::date - 1 AS last_day
)
SELECT array_agg(d.day ORDER BY d.day)
  FROM (
    SELECT g::date AS day
      FROM bounds b, generate_series(b.first_day::timestamp, b.last_day::timestamp, interval '1 day') g
     WHERE NOT EXISTS (SELECT 1 FROM agent_telemetry_rollup_days r WHERE r.day = g::date)
     ORDER BY 1
     LIMIT :p_max_days
  ) d
""")

_ROLLUP_TELEMETRY = text(f"""
INSERT INTO agent_telemetry_daily (
  day, event_type, name, client, actor_type, outcome, error_kind, error_code,
  events, actors, companies, latency_ms_p50, latency_ms_p95
)
SELECT m.day, m.event_type, m.name, m.client, m.actor_type, m.outcome, m.error_kind, m.error_code,
       count(*), count(DISTINCT m.actor_id), count(DISTINCT m.company_id),
       percentile_disc(0.5) WITHIN GROUP (ORDER BY m.latency_ms),
       percentile_disc(0.95) WITHIN GROUP (ORDER BY m.latency_ms)
  FROM (
    SELECT (e.created_at AT TIME ZONE 'UTC')::date AS day,
           e.event_type,
           e.company_id,
           nullif(e.data->>'actorId', '') AS actor_id,
           CASE e.event_type
             WHEN 'mcp.tool_called' THEN {_TOOL}
             WHEN 'mcp.skill_loaded' THEN
               CASE WHEN e.data->>'tier' = 'own' THEN '(own)'
                    WHEN e.data->>'slug' ~ '^[a-z0-9][a-z0-9/_-]{{0,79}}$' THEN e.data->>'slug'
                    ELSE '(other)' END
             WHEN 'mcp.workflow_started' THEN
               CASE WHEN e.data->>'slug' ~ '^[a-z0-9][a-z0-9/_-]{{0,79}}$' THEN e.data->>'slug' ELSE '(other)' END
             WHEN 'mcp.resource_read' THEN coalesce(substring(e.data->>'kind' FROM '^[a-z_]{{1,32}}$'), '(other)')
             -- Feedback names a tool in its own words; only the product's tool namespaces are kept.
             WHEN 'agent.feedback' THEN
               CASE WHEN coalesce(e.data->>'toolName', '') = '' THEN ''
                    WHEN e.data->>'toolName' ~ '^(gnubok|accounted)_[a-z0-9_]{{1,80}}$' THEN e.data->>'toolName'
                    ELSE '(other)' END
             ELSE ''
           END AS name,
           {_CLIENT} AS client,
           coalesce(substring(e.data->>'actorType' FROM '^[a-z_]{{1,32}}$'), '') AS actor_type,
           CASE
             WHEN e.event_type = 'agent.feedback' THEN coalesce(substring(e.data->>'sentiment' FROM '^[a-z_]{{1,32}}$'), '(other)')
             WHEN e.data->>'success' = 'true' THEN 'ok'
             WHEN e.data->>'success' = 'false' THEN 'error'
             ELSE ''
           END AS outcome,
           coalesce(substring(e.data->>'errorKind' FROM '^[a-z_]{{1,40}}$'), '') AS error_kind,
           CASE
             WHEN e.data->>'errorCode' IS NULL THEN ''
             WHEN e.data->>'errorCode' ~ '^[A-Z][A-Z0-9_]{{0,63}}$' THEN e.data->>'errorCode'
             ELSE '(other)'
           END AS error_code,
           CASE WHEN e.data->>'latencyMs' ~ '^[0-9]{{1,9}}$' THEN (e.data->>'latencyMs')::integer END AS latency_ms
      FROM event_log e
     WHERE e.created_at >= CAST(:v_from AS timestamptz)
       AND e.created_at < CAST(:v_to AS timestamptz)
       AND (e.event_type LIKE 'mcp.%' OR e.event_type LIKE 'agent.%')
  ) m
 WHERE m.day = ANY (CAST(:v_days AS date[]))
 GROUP BY 1, 2, 3, 4, 5, 6, 7, 8
""")

# Agents do not send Mcp-Session-Id (no prod call has carried one), so a session is inferred the usual way: the same
# agent (session id when there is one, else the API key), with more than 30 minutes of silence starting a new one.
# Calls from the day before are read so a session that crossed midnight keeps its real predecessor.
_ROLLUP_TRANSITIONS = text(f"""
INSERT INTO agent_tool_transitions_daily (
  day, client, from_tool, from_outcome, to_tool, to_outcome, transitions, actors, companies
)
SELECT t.day, t.client, t.from_tool, t.from_outcome, t.to_tool, t.to_outcome,
       count(*), count(DISTINCT t.agent), count(DISTINCT t.company_id)
  FROM (
    SELECT (c.created_at AT TIME ZONE 'UTC')::date AS day,
           c.agent,
           c.company_id,
           c.client,
           CASE WHEN lag(c.created_at) OVER w IS NULL OR c.created_at - lag(c.created_at) OVER w > interval '30 minutes'
                THEN '(start)' ELSE lag(c.tool) OVER w END AS from_tool,
           CASE WHEN lag(c.created_at) OVER w IS NULL OR c.created_at - lag(c.created_at) OVER w > interval '30 minutes'
                THEN '' ELSE lag(c.outcome) OVER w END AS from_outcome,
           c.tool AS to_tool,
           c.outcome AS to_outcome
      FROM (
        SELECT e.created_at,
               e.sequence,
               e.company_id,
               coalesce(nullif(e.data->>'sessionId', ''), nullif(e.data->>'actorId', '')) AS agent,
               {_CLIENT} AS client,
               {_TOOL} AS tool,
               CASE WHEN e.data->>'success' = 'true' THEN 'ok' ELSE 'error' END AS outcome
          FROM event_log e
         WHERE e.event_type = 'mcp.tool_called'
           AND e.created_at >= CAST(:v_from AS timestamptz) - interval '1 day'
           AND e.created_at < CAST(:v_to AS timestamptz)
           AND coalesce(nullif(e.data->>'sessionId', ''), nullif(e.data->>'actorId', '')) IS NOT NULL
      ) c
    WINDOW w AS (PARTITION BY c.agent ORDER BY c.created_at, c.sequence)
  ) t
 WHERE t.day = ANY (CAST(:v_days AS date[]))
 GROUP BY 1, 2, 3, 4, 5, 6
""")

_MARK_ROLLED = text("INSERT INTO agent_telemetry_rollup_days (day) SELECT unnest(CAST(:v_days AS date[]))")


async def rollup_agent_telemetry(session: AsyncSession, *, p_since: datetime, p_max_days: int = 1) -> int:
  """Rolls whole UTC days of event_log agent telemetry (mcp.*, agent.*) into the anonymous daily tables, oldest first,
  each day once. Returns the days rolled; 0 when none is left."""
  if p_since is None:
    raise InvalidParameterValue("p_since is required")
  if p_max_days is None or p_max_days < 1 or p_max_days > 400:
    raise InvalidParameterValue("p_max_days must be between 1 and 400")

  # PostgREST's pre-request hook gave this RPC 30 s; the rest of the cleanup keeps the timeout it had.
  # A failed call leaves it to the caller's savepoint rollback, which undoes the set_config too.
  previous = (await session.execute(text("SELECT current_setting('statement_timeout')"))).scalar_one()
  await apply_rpc_statement_timeout(session, "rollup_agent_telemetry")
  rolled = await _rollup(session, p_since, p_max_days)
  await session.execute(text("SELECT set_config('statement_timeout', :t, true)"), {"t": previous})
  return rolled


async def _rollup(session: AsyncSession, p_since: datetime, p_max_days: int) -> int:
  # Two runs at once would pick the same days and fail on the primary key.
  await session.execute(text("SELECT pg_advisory_xact_lock(hashtext('public.rollup_agent_telemetry'))"))

  days = (await session.execute(_ROLLUP_DAYS, {"p_since": p_since, "p_max_days": p_max_days})).scalar_one()
  if not days:
    return 0

  bounds = (
    await session.execute(
      text("SELECT (CAST(:first AS date)::timestamp AT TIME ZONE 'UTC') AS v_from, ((CAST(:last AS date) + 1)::timestamp AT TIME ZONE 'UTC') AS v_to"),
      {"first": days[0], "last": days[-1]},
    )
  ).one()
  params = {"v_from": bounds.v_from, "v_to": bounds.v_to, "v_days": days}
  await session.execute(_ROLLUP_TELEMETRY, params)
  await session.execute(_ROLLUP_TRANSITIONS, params)
  await session.execute(_MARK_ROLLED, {"v_days": days})
  return len(days)
