"""Port of tests/pg/voucher-series-standard-default.pg.test.ts (3 cases): the
`company_settings.default_voucher_series_per_source_type` column default (migration 20260906210500, issue #2184,
re-stated by 20260907160200 for rot_rut_reclaim; in Fortknox it is the column definition in the baseline).

Three invariants, all against the real column:
  1. a fresh row gets the standard set, equal to STANDARD_VOUCHER_SERIES_MAP, the constant the settings action writes,
     so a new company and "Använd standarduppsättningen" mean the same thing;
  2. the default names every source type journal_entries accepts, so a new source type cannot slip back onto 'A'
     through the resolver's fallback;
  3. re-applying the default-setting DDL leaves an existing all-A row alone: the standard set reaches an existing
     company only when it asks for it.

Accounted re-ran its latest default-setting migration file. Fortknox's migrations are squashed into the baseline, so
case 3 re-runs the same statement that migration was (`ALTER COLUMN ... SET DEFAULT <map>`) with the column's current
default, which is what the latest migration set. The test session rolls back, so the re-applied default never leaks.
"""

import json
import re
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.voucher_series_resolver import STANDARD_VOUCHER_SERIES_MAP
from api.tests.fixtures.pg import seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LEGACY_ALL_A: dict[str, str] = dict.fromkeys(STANDARD_VOUCHER_SERIES_MAP, "A")


async def latest_default_ddl(session: AsyncSession) -> str:
  """The latest default-setting migration: the column's current DEFAULT expression, re-stated."""
  expr = (
    await session.execute(
      text("""
        SELECT pg_get_expr(d.adbin, d.adrelid)
          FROM pg_attrdef d
          JOIN pg_attribute a ON a.attrelid = d.adrelid AND a.attnum = d.adnum
         WHERE d.adrelid = 'public.company_settings'::regclass
           AND a.attname = 'default_voucher_series_per_source_type'
      """)
    )
  ).scalar_one()
  return f"ALTER TABLE public.company_settings ALTER COLUMN default_voucher_series_per_source_type SET DEFAULT {expr}"


async def insert_settings(session: AsyncSession) -> UUID:
  s = await seed_company(session)
  # A trigger may already have created the row; either way one exists after this.
  await session.execute(text("INSERT INTO public.company_settings (company_id) VALUES (:c) ON CONFLICT DO NOTHING"), {"c": s.company_id})
  return s.company_id


async def read_map(session: AsyncSession, company_id: UUID) -> Any:
  return (
    await session.execute(
      text("SELECT default_voucher_series_per_source_type FROM public.company_settings WHERE company_id = :c"),
      {"c": company_id},
    )
  ).scalar_one()


@behind_pin("files", "tests/pg/voucher-series-standard-default.pg.test.ts", "the default series map changed")
async def test_gives_a_fresh_row_the_standard_set_equal_to_standard_voucher_series_map(session: AsyncSession) -> None:
  company_id = await insert_settings(session)
  assert await read_map(session, company_id) == STANDARD_VOUCHER_SERIES_MAP


@behind_pin("files", "tests/pg/voucher-series-standard-default.pg.test.ts", "the default series map changed")
async def test_names_every_source_type_the_journal_entries_check_accepts(session: AsyncSession) -> None:
  defs = (
    (
      await session.execute(
        text("""
        SELECT pg_get_constraintdef(oid) AS def
          FROM pg_constraint
         WHERE conrelid = 'public.journal_entries'::regclass
           AND conname = 'journal_entries_source_type_check'
      """)
      )
    )
    .scalars()
    .all()
  )
  assert len(defs) == 1
  accepted = sorted(re.findall(r"'([a-z_]+)'", defs[0]))
  assert len(accepted) > 0

  company_id = await insert_settings(session)
  assert sorted(await read_map(session, company_id)) == accepted


@behind_pin("files", "tests/pg/voucher-series-standard-default.pg.test.ts", "the default series map changed")
async def test_re_applying_the_migration_leaves_an_existing_all_a_row_untouched(session: AsyncSession) -> None:
  existing = await insert_settings(session)
  await session.execute(
    text("UPDATE public.company_settings SET default_voucher_series_per_source_type = CAST(:m AS jsonb) WHERE company_id = :c"),
    {"c": existing, "m": json.dumps(LEGACY_ALL_A)},
  )

  await session.execute(text(await latest_default_ddl(session)))

  assert await read_map(session, existing) == LEGACY_ALL_A
  # ...while a row created afterwards still starts on the standard set.
  fresh = await insert_settings(session)
  assert await read_map(session, fresh) == STANDARD_VOUCHER_SERIES_MAP
