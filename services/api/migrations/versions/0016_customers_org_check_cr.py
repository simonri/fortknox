r"""customers_individual_no_org_number trims a carriage return again, as Accounted's constraint does.

Accounted (migration 20261118131500) trims E' \t\n\r' before it calls an org number blank. pg_dump writes the carriage
return as the raw character, and generating 0006_platform_schema_01.sql turned it into a line feed, so a private
person's card with a blank " \r\n" org number was refused here and accepted there. Every row that passes the narrower
check passes this one.

Revision ID: 0016_customers_org_check_cr
Revises: 0015_payroll_config_2027
Create Date: 2026-12-22
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0016_customers_org_check_cr"
down_revision: str | None = "0015_payroll_config_2027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CONSTRAINT = "customers_individual_no_org_number"


def _replace(blanks: str) -> None:
  op.execute(f"""
    ALTER TABLE public.customers
      DROP CONSTRAINT {CONSTRAINT},
      ADD CONSTRAINT {CONSTRAINT} CHECK (customer_type <> 'individual' OR btrim(coalesce(org_number, ''), {blanks}) = '')
  """)
  # Dropping the constraint took its comment with it.
  op.execute(f"""
    COMMENT ON CONSTRAINT {CONSTRAINT} ON public.customers IS
      'A private person has no org number: the personnummer is held encrypted in personal_number. '
      'An org_number that is empty or only whitespace counts as none.'
  """)


def upgrade() -> None:
  _replace(r"E' \t\n\r'")


def downgrade() -> None:
  _replace(r"E' \t\n\n'")
