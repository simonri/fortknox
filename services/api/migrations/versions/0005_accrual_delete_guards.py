"""Posted accrual rows cannot be deleted (bookkeeping.tests.01, DECISIONS 2026-11-17).

Accounted's DELETE policies on accrual_schedule_installments ("delete own-company accrual_installments": USING ...
AND journal_entry_id IS NULL) and accrual_schedules ("delete own-company accrual_schedules": USING ... AND NOT EXISTS a
posted installment) carried a tenancy condition, which the app replaces (PLAN 4.1 step 4), and an integrity condition:
a row tied to a verifikat stays. That half is kept in SQL (PLAN 4.1 step 5) as two BEFORE DELETE triggers. Where RLS
filtered the row out silently, the trigger raises.

Revision ID: 0005_accrual_delete_guards
Revises: 0004_users_email_change
Create Date: 2026-11-17
"""

from collections.abc import Sequence

from alembic import op
from alembic_utils.pg_function import PGFunction
from alembic_utils.pg_trigger import PGTrigger

revision: str = "0005_accrual_delete_guards"
down_revision: str | None = "0004_users_email_change"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FUNCTIONS = [
  """CREATE FUNCTION public.enforce_accrual_installment_delete_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF OLD.journal_entry_id IS NOT NULL THEN
    RAISE EXCEPTION 'Cannot delete a posted accrual installment (id=%)', OLD.id
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN OLD;
END;
$$""",
  """CREATE FUNCTION public.enforce_accrual_schedule_delete_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM public.accrual_schedule_installments
     WHERE schedule_id = OLD.id AND journal_entry_id IS NOT NULL
  ) THEN
    RAISE EXCEPTION 'Cannot delete an accrual schedule with posted installments (id=%)', OLD.id
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN OLD;
END;
$$""",
]

TRIGGERS = [
  """CREATE TRIGGER enforce_accrual_installment_delete_guard BEFORE DELETE ON public.accrual_schedule_installments
    FOR EACH ROW EXECUTE FUNCTION public.enforce_accrual_installment_delete_guard()""",
  """CREATE TRIGGER enforce_accrual_schedule_delete_guard BEFORE DELETE ON public.accrual_schedules
    FOR EACH ROW EXECUTE FUNCTION public.enforce_accrual_schedule_delete_guard()""",
]


def upgrade() -> None:
  for sql in FUNCTIONS:
    op.create_entity(PGFunction.from_sql(sql))
  for sql in TRIGGERS:
    op.create_entity(PGTrigger.from_sql(sql))


def downgrade() -> None:
  for sql in TRIGGERS:
    op.drop_entity(PGTrigger.from_sql(sql))
  for sql in FUNCTIONS:
    op.drop_entity(PGFunction.from_sql(sql))
