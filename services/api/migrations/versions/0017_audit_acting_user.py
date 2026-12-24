r"""The audit log names who a write without a session user acts for.

Accounted runs attest_supplier_invoice as the service role, because a viewer the attest policy names may attest while
enforce_company_writer_role refuses a viewer's own session, and its x-accounted-actor header keeps the audit log on the
signed-in user. Fortknox clears app.user_id for that write and has no such header, so the log fell back to the row's
user_id: the registrant. service_request_actor() now reads the person from app.acting_user_id
(api.common.db.DBContext.acting_user_id) first. Only the audit triggers call it; no permission check does.

Revision ID: 0017_audit_acting_user
Revises: 0017_bank_row_booked_anchors
Create Date: 2026-12-23
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0017_audit_acting_user"
down_revision: str | None = "0017_bank_row_booked_anchors"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = r"""CREATE OR REPLACE FUNCTION public.service_request_actor(OUT user_id uuid, OUT actor_type text, OUT actor_label text) RETURNS record
    LANGUAGE plpgsql STABLE
    SET search_path TO ''
    AS $_$
DECLARE
  v_headers text;
  v_actor   jsonb;
BEGIN
  -- The API acts for a person in a transaction it runs without a session user
  -- (DBContext.acting_user_id); the credential is app.actor_type(), which the
  -- callers read first.
  user_id := nullif(current_setting('app.acting_user_id', true), '')::uuid;
  IF user_id IS NOT NULL THEN
    RETURN;
  END IF;

  -- Only the service role may name someone else.
  IF current_setting('role', true) IS DISTINCT FROM 'service_role' THEN
    RETURN;
  END IF;

  -- A request without the header costs no parse and no exception block.
  v_headers := current_setting('request.headers', true);
  IF v_headers IS NULL OR strpos(v_headers, 'x-accounted-actor') = 0 THEN
    RETURN;
  END IF;

  -- Record-only: anything unreadable names nobody instead of failing the write.
  BEGIN
    v_actor := (v_headers::jsonb ->> 'x-accounted-actor')::jsonb;
  EXCEPTION WHEN OTHERS THEN
    RETURN;
  END;
  IF jsonb_typeof(v_actor) IS DISTINCT FROM 'object' THEN
    RETURN;
  END IF;

  IF (v_actor ->> 'user_id') ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' THEN
    user_id := (v_actor ->> 'user_id')::uuid;
  END IF;
  -- The values audit_log_actor_type_check allows; anything else names no credential.
  IF (v_actor ->> 'type') IN ('user', 'api_key', 'mcp_oauth', 'cron', 'system', 'agent_chat', 'service_account') THEN
    actor_type := v_actor ->> 'type';
    actor_label := left(nullif(btrim(v_actor ->> 'label'), ''), 200);
  END IF;
END;
$_$"""

DOWNGRADE = r"""CREATE OR REPLACE FUNCTION public.service_request_actor(OUT user_id uuid, OUT actor_type text, OUT actor_label text) RETURNS record
    LANGUAGE plpgsql STABLE
    SET search_path TO ''
    AS $_$
DECLARE
  v_headers text;
  v_actor   jsonb;
BEGIN
  -- Only the service role may name someone else.
  IF current_setting('role', true) IS DISTINCT FROM 'service_role' THEN
    RETURN;
  END IF;

  -- A request without the header costs no parse and no exception block.
  v_headers := current_setting('request.headers', true);
  IF v_headers IS NULL OR strpos(v_headers, 'x-accounted-actor') = 0 THEN
    RETURN;
  END IF;

  -- Record-only: anything unreadable names nobody instead of failing the write.
  BEGIN
    v_actor := (v_headers::jsonb ->> 'x-accounted-actor')::jsonb;
  EXCEPTION WHEN OTHERS THEN
    RETURN;
  END;
  IF jsonb_typeof(v_actor) IS DISTINCT FROM 'object' THEN
    RETURN;
  END IF;

  IF (v_actor ->> 'user_id') ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' THEN
    user_id := (v_actor ->> 'user_id')::uuid;
  END IF;
  -- The values audit_log_actor_type_check allows; anything else names no credential.
  IF (v_actor ->> 'type') IN ('user', 'api_key', 'mcp_oauth', 'cron', 'system', 'agent_chat', 'service_account') THEN
    actor_type := v_actor ->> 'type';
    actor_label := left(nullif(btrim(v_actor ->> 'label'), ''), 200);
  END IF;
END;
$_$"""

HEADER_COMMENT = """Who a service-role PostgREST request acts for, from its x-accounted-actor header \
(src/lib/supabase/actor-header.ts): the person (user_id), the credential type and its label. All NULL for any other role, \
without the header, or when the header cannot be read. Asserted by the application server, read by write_audit_log and \
write_sie_header_audit."""
ACTING_COMMENT = "Who a write without a session user acts for: the person app.acting_user_id names (DBContext). Without one: "


def _replace(function: str, comment: str) -> None:
  bind = op.get_bind()
  bind.exec_driver_sql(function)
  bind.exec_driver_sql(f"COMMENT ON FUNCTION public.service_request_actor() IS '{comment}'")


def upgrade() -> None:
  _replace(UPGRADE, ACTING_COMMENT + HEADER_COMMENT)


def downgrade() -> None:
  _replace(DOWNGRADE, HEADER_COMMENT)
