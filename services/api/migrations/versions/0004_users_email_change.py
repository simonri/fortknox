"""A login-address change awaiting its confirmations, on the account row (auth.api.01, DECISIONS 2026-11-16).

GoTrue held a secure email change on auth.users (email_change, email_change_token_current/_new,
email_change_sent_at, email_change_confirm_status) and moved the address only after both mailboxes confirmed. Auth0
changes an address at once, so Fortknox keeps the pending change on `users`, the auth.users replacement, with the
same column names; the tokens are stored as SHA-256 hex digests, never in clear.

Revision ID: 0004_users_email_change
Revises: 0003_reviewed_functions
Create Date: 2026-11-16
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004_users_email_change"
down_revision: str | None = "0003_reviewed_functions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
  op.add_column("users", sa.Column("email_change", sa.Text(), nullable=True))
  op.add_column("users", sa.Column("email_change_token_current", sa.Text(), nullable=True))
  op.add_column("users", sa.Column("email_change_token_new", sa.Text(), nullable=True))
  op.add_column("users", sa.Column("email_change_sent_at", sa.TIMESTAMP(timezone=True), nullable=True))
  op.add_column("users", sa.Column("email_change_confirm_status", sa.SmallInteger(), nullable=False, server_default=sa.text("0")))


def downgrade() -> None:
  for column in ("email_change_confirm_status", "email_change_sent_at", "email_change_token_new", "email_change_token_current", "email_change"):
    op.drop_column("users", column)
