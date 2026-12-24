"""is_transaction_booked reads bank_row_anchors (Accounted at the f55bc8614 pin).

A bank row is booked when a standing verifikat holds its bank line: one that is posted, or whose standing correction is.
The four anchor lookups the function spelled out counted a pointer or link to a reversed verifikat too. The view was
created by 0012_platform_schema_06_views.

Revision ID: 0017_bank_row_booked_anchors
Revises: 0016_customers_org_check_cr
Create Date: 2026-12-23
"""

from collections.abc import Sequence

from alembic import op
from alembic_utils.pg_function import PGFunction

revision: str = "0017_bank_row_booked_anchors"
down_revision: str | None = "0016_customers_org_check_cr"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = """CREATE FUNCTION public.is_transaction_booked(p_transaction_id uuid) RETURNS boolean
    LANGUAGE sql STABLE
    AS $$
  SELECT EXISTS (SELECT 1 FROM public.bank_row_anchors a WHERE a.transaction_id = p_transaction_id);
$$"""

DOWNGRADE = """CREATE FUNCTION public.is_transaction_booked(p_transaction_id uuid) RETURNS boolean
    LANGUAGE sql STABLE
    AS $$
  SELECT
    EXISTS (
      SELECT 1 FROM public.transactions t
      WHERE t.id = p_transaction_id
        AND t.journal_entry_id IS NOT NULL
    )
    OR EXISTS (
      SELECT 1 FROM public.invoice_payments ip
      WHERE ip.transaction_id = p_transaction_id
    )
    OR EXISTS (
      SELECT 1 FROM public.supplier_invoice_payments sip
      WHERE sip.transaction_id = p_transaction_id
    )
    OR EXISTS (
      SELECT 1 FROM public.transaction_voucher_links tvl
      WHERE tvl.transaction_id = p_transaction_id
    );
$$"""


def upgrade() -> None:
  op.replace_entity(PGFunction.from_sql(UPGRADE))


def downgrade() -> None:
  op.replace_entity(PGFunction.from_sql(DOWNGRADE))
