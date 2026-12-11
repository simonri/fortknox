"""The shared membership checks leave the invoicer role out (Accounted migration 20261027130000, part 2).

user_company_ids() and caller_can_write_company() stay in SQL because kept triggers call them (caller_is_company_member,
enforce_company_writer_role; DECISIONS 2026-11-16). At the f55bc8614 pin both refuse an 'invoicer' member: the role
starts from nothing and is given back only what invoicing reads. Existing roles get exactly what they got before.
Their Python twins in api.companies.permissions follow (tenancy.delta.08).

Revision ID: 0014_invoicer_membership_helpers
Revises: 0013_support_sie_removal
Create Date: 2026-12-07
"""

from collections.abc import Sequence

from alembic import op
from alembic_utils.pg_function import PGFunction

revision: str = "0014_invoicer_membership_helpers"
down_revision: str | None = "0013_support_sie_removal"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = [
  """CREATE FUNCTION public.user_company_ids() RETURNS SETOF uuid
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
  SELECT cm.company_id
  FROM public.company_members cm
  JOIN public.companies c ON c.id = cm.company_id
  WHERE cm.user_id = app.current_user_id()
    AND cm.role <> 'invoicer'
    AND c.archived_at IS NULL;
$$""",
  """CREATE FUNCTION public.caller_can_write_company(p_company_id uuid) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
  -- No archived_at filter here: archived companies are already frozen by the
  -- migration-reset triggers, which must keep producing their own message.
  SELECT p_company_id IS NOT NULL AND EXISTS (
    SELECT 1
    FROM public.company_members cm
    WHERE cm.user_id = app.current_user_id()
      AND cm.company_id = p_company_id
      AND cm.role NOT IN ('viewer', 'invoicer')
  );
$$""",
]

DOWNGRADE = [
  """CREATE FUNCTION public.user_company_ids() RETURNS SETOF uuid
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
  SELECT cm.company_id
  FROM public.company_members cm
  JOIN public.companies c ON c.id = cm.company_id
  WHERE cm.user_id = app.current_user_id()
    AND c.archived_at IS NULL;
$$""",
  """CREATE FUNCTION public.caller_can_write_company(p_company_id uuid) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
  -- No archived_at filter here: archived companies are already frozen by the
  -- migration-reset triggers, which must keep producing their own message.
  SELECT p_company_id IS NOT NULL AND EXISTS (
    SELECT 1
    FROM public.company_members cm
    WHERE cm.user_id = app.current_user_id()
      AND cm.company_id = p_company_id
      AND cm.role <> 'viewer'
  );
$$""",
]


def upgrade() -> None:
  for sql in UPGRADE:
    op.replace_entity(PGFunction.from_sql(sql))


def downgrade() -> None:
  for sql in DOWNGRADE:
    op.replace_entity(PGFunction.from_sql(sql))
