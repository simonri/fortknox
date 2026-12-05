"""The support removal of an undone SIE import (Accounted migration 20261120140000, crm#1954; RULINGS 16).

Accounted's founder-approved exception (2026-11-20) to Hard Rules 1 and 4, ported on the user's approval of
2026-12-05: three kept trigger functions get the branch that migration added, each honoured only while the transaction
holds a setting naming the import.

- retain_sie_batch_entry: a reversed verifikat of the undone import named by gnubok.support_sie_removal may be
  deleted (with gnubok.allow_delete, which the DELETE guards already honour).
- enforce_journal_entry_immutability and enforce_period_lock (migration 017's enforcement triggers): a posted
  verifikat of the replacement import named by gnubok.support_sie_renumber may change voucher_number (and updated_at)
  and nothing else, in a locked but not closed year too.

support_remove_undone_sie_import itself is a Python service (api.bookkeeping.support_sie_removal, disposition
python_service), which sets both flags only through api.common.db.sanctioned(). Accounted also required current_user
to be the owner of that SECURITY DEFINER function; with the function in Python that clause would never pass, and
Fortknox connects as the schema owner (DECISIONS 2026-11-15), so the flag is the gate.

Revision ID: 0013_support_sie_removal
Revises: 0012_platform_schema_06_views
Create Date: 2026-12-05
"""

from collections.abc import Sequence

from alembic import op
from alembic_utils.pg_function import PGFunction

revision: str = "0013_support_sie_removal"
down_revision: str | None = "0012_platform_schema_06_views"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FUNCTIONS = [
  """CREATE FUNCTION public.retain_sie_batch_entry() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF OLD.import_batch_id IS NOT NULL THEN
    IF current_setting('gnubok.sandbox_cleanup', true) = 'true'
      AND current_user = (SELECT pg_get_userbyid(proowner) FROM pg_proc
        WHERE oid = 'public.cleanup_sandbox_user(uuid)'::regprocedure)
      AND (SELECT bool_and(cs.is_sandbox IS TRUE) FROM public.company_settings cs
        WHERE cs.company_id = OLD.company_id) IS TRUE THEN RETURN OLD; END IF;
    -- support_remove_undone_sie_import (crm#1954): a reversed verifikat of
    -- the one undone import it names. Fortknox ports the function to Python
    -- (api.bookkeeping.support_sie_removal), which sets the flag through
    -- sanctioned() around its one DELETE.
    IF coalesce(current_setting('gnubok.support_sie_removal', true), '') <> '' THEN
      IF current_setting('gnubok.support_sie_removal', true) = OLD.import_batch_id::text
        AND OLD.status = 'reversed'
      THEN RETURN OLD; END IF;
    END IF;
    RAISE EXCEPTION 'SIE batch entries cannot be deleted; use batch storno' USING ERRCODE = '55000';
  END IF;
  RETURN OLD;
END;
$$""",
  """CREATE FUNCTION public.enforce_journal_entry_immutability() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_last_number integer;
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF current_setting('gnubok.allow_delete', true) = 'true' THEN
      RETURN OLD;
    END IF;
    RAISE EXCEPTION 'Cannot delete journal entries (id: %, status: %). Use cancelled status instead.',
      OLD.id, OLD.status;
  END IF;

  IF OLD.status = 'draft' AND NEW.status IN ('draft', 'posted', 'cancelled') THEN
    IF NEW.status = 'posted' AND current_user IN ('anon', 'authenticated') THEN
      SELECT vs.last_number INTO v_last_number
      FROM public.voucher_sequences vs
      WHERE vs.company_id = NEW.company_id
        AND vs.fiscal_period_id = NEW.fiscal_period_id
        AND vs.voucher_series = NEW.voucher_series;
      IF NEW.voucher_number IS NULL OR NEW.voucher_number <= 0
         OR v_last_number IS NULL OR NEW.voucher_number > v_last_number THEN
        RAISE EXCEPTION 'journal_entries: voucher number % was not issued by the sequence; post through commit_journal_entry',
          NEW.voucher_number USING ERRCODE = '42501';
      END IF;
    END IF;
    RETURN NEW;
  END IF;

  IF OLD.status = 'posted' AND NEW.status IN ('reversed', 'cancelled') THEN
    IF NEW.status = 'reversed' THEN
      -- Unchanged from the live definition: the storno path sets
      -- reversed_by_id alongside the status, so this stays an enumerated list.
      IF NEW.description != OLD.description OR NEW.entry_date != OLD.entry_date
         OR NEW.fiscal_period_id != OLD.fiscal_period_id
         OR NEW.voucher_number != OLD.voucher_number
         OR NEW.commit_method IS DISTINCT FROM OLD.commit_method
         OR NEW.rubric_version IS DISTINCT FROM OLD.rubric_version
         OR NEW.source_voucher_series IS DISTINCT FROM OLD.source_voucher_series
         OR NEW.source_voucher_number IS DISTINCT FROM OLD.source_voucher_number THEN
        RAISE EXCEPTION 'Cannot modify fields of a posted entry during reversal (id: %)', OLD.id;
      END IF;
    ELSE
      -- cancelled: nothing but the status may move.
      IF (to_jsonb(NEW) - 'status' - 'updated_at') != (to_jsonb(OLD) - 'status' - 'updated_at') THEN
        RAISE EXCEPTION 'Cannot modify fields of a posted entry during cancellation (id: %)', OLD.id;
      END IF;
    END IF;
    RETURN NEW;
  END IF;

  -- Narrow un-reversal path: when delete_last_voucher removes a storno entry,
  -- it flips the original from 'reversed' back to 'posted'. No other fields
  -- may change, and the bypass flag must be set.
  IF OLD.status = 'reversed' AND NEW.status = 'posted'
     AND current_setting('gnubok.allow_delete', true) = 'true' THEN
    IF NEW.description != OLD.description OR NEW.entry_date != OLD.entry_date
       OR NEW.fiscal_period_id != OLD.fiscal_period_id
       OR NEW.voucher_number != OLD.voucher_number THEN
      RAISE EXCEPTION 'Cannot modify fields during un-reversal (id: %)', OLD.id;
    END IF;
    RETURN NEW;
  END IF;

  -- Notes-only annotation on a committed entry (posted/reversed/cancelled).
  IF OLD.status = NEW.status
     AND OLD.status IN ('posted', 'reversed', 'cancelled')
     AND (to_jsonb(NEW) - 'notes' - 'updated_at')
       = (to_jsonb(OLD) - 'notes' - 'updated_at') THEN
    RETURN NEW;
  END IF;

  -- Source-type re-tag of a mis-typed opening balance (mark_entry_as_opening_balance).
  IF OLD.status = NEW.status
     AND OLD.status = 'posted'
     AND current_setting('gnubok.allow_source_type_retag', true) = 'true'
     AND OLD.source_type IN ('manual', 'import')
     AND NEW.source_type = 'opening_balance'
     AND (to_jsonb(NEW) - 'source_type' - 'updated_at')
       = (to_jsonb(OLD) - 'source_type' - 'updated_at') THEN
    RETURN NEW;
  END IF;

  -- Metadata rättelse of a posted verifikation (correct_entry_metadata).
  IF OLD.status = NEW.status
     AND OLD.status = 'posted'
     AND current_setting('gnubok.allow_metadata_rattelse', true) = 'true'
     AND (to_jsonb(NEW) - 'description' - 'entry_date' - 'updated_at')
       = (to_jsonb(OLD) - 'description' - 'entry_date' - 'updated_at') THEN
    RETURN NEW;
  END IF;

  -- Renumbering by support_remove_undone_sie_import (crm#1954): a posted
  -- verifikat of the one replacement import it names gets its old-system
  -- number. Only voucher_number (and updated_at) may change, and only while
  -- api.bookkeeping.support_sie_removal holds the flag (sanctioned()).
  IF OLD.status = 'posted' AND NEW.status = 'posted'
     AND coalesce(current_setting('gnubok.support_sie_renumber', true), '') <> '' THEN
    IF current_setting('gnubok.support_sie_renumber', true) = OLD.import_batch_id::text
       AND (to_jsonb(NEW) - 'voucher_number' - 'updated_at')
         = (to_jsonb(OLD) - 'voucher_number' - 'updated_at') THEN
      RETURN NEW;
    END IF;
  END IF;

  RAISE EXCEPTION 'Cannot modify a % journal entry (id: %). Committed entries are immutable per Bokforingslagen.',
    OLD.status, OLD.id;
END;
$$""",
  """CREATE FUNCTION public.enforce_period_lock() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_is_closed boolean;
  v_locked_at timestamptz;
  v_period_name text;
BEGIN
  SELECT is_closed, locked_at, name
  INTO v_is_closed, v_locked_at, v_period_name
  FROM public.fiscal_periods
  WHERE id = NEW.fiscal_period_id;

  IF v_is_closed OR v_locked_at IS NOT NULL THEN
    -- Renumbering by support_remove_undone_sie_import (crm#1954) in a
    -- locked, not closed, year: a posted verifikat of the one replacement
    -- import it names, voucher_number (and updated_at) only, while
    -- api.bookkeeping.support_sie_removal holds the flag (sanctioned()).
    IF TG_OP = 'UPDATE' AND NOT coalesce(v_is_closed, false)
       AND coalesce(current_setting('gnubok.support_sie_renumber', true), '') <> '' THEN
      IF OLD.status = 'posted' AND NEW.status = 'posted'
         AND current_setting('gnubok.support_sie_renumber', true) = OLD.import_batch_id::text
         AND (to_jsonb(NEW) - 'voucher_number' - 'updated_at')
           = (to_jsonb(OLD) - 'voucher_number' - 'updated_at') THEN
        RETURN NEW;
      END IF;
    END IF;
    RAISE EXCEPTION 'Cannot write to locked/closed fiscal period "%" (is_closed=%, locked_at=%)',
      v_period_name, v_is_closed, v_locked_at;
  END IF;

  RETURN NEW;
END;
$$""",
]


def upgrade() -> None:
  for sql in FUNCTIONS:
    op.replace_entity(PGFunction.from_sql(sql))


def downgrade() -> None:
  raise NotImplementedError("0013_support_sie_removal replaces kept functions in place; restore from a backup instead")
