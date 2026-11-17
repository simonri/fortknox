"""Port of tests/pg/voucher-series-labels.pg.test.ts (7 cases): the `company_settings.voucher_series_labels` shape rule
(migrations 20260906131300 and 20260906134700, kept in the Fortknox baseline as sql_integrity).

The API validates the map through UpdateSettingsSchema; this CHECK is what stops a write that bypasses the route
(admin script, backfill, server path) from storing a map the series pickers cannot handle. Under test:
`voucher_series_labels_valid(jsonb)` and the constraint that wraps it. User-less session on purpose: the object is the
CHECK, not tenancy.
"""

from typing import Any
from uuid import UUID

import pytest
from api.tests.fixtures.pg import refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CHECK_VIOLATION = "23514"


async def seed_settings(session: AsyncSession) -> UUID:
  s = await seed_company(session)
  # A trigger may already have created the row; either way one exists after this.
  await session.execute(text("INSERT INTO public.company_settings (company_id) VALUES (:c) ON CONFLICT DO NOTHING"), {"c": s.company_id})
  return s.company_id


async def set_labels(session: AsyncSession, company_id: UUID, labels: str) -> None:
  await session.execute(
    text("UPDATE public.company_settings SET voucher_series_labels = CAST(:labels AS jsonb) WHERE company_id = :c"),
    {"c": company_id, "labels": labels},
  )


async def expect_rejected(session: AsyncSession, company_id: UUID, labels: str) -> None:
  async with refused(session) as refusal:
    await set_labels(session, company_id, labels)
  assert refusal.sqlstate == CHECK_VIOLATION


async def read_labels(session: AsyncSession, company_id: UUID) -> Any:
  return (await session.execute(text("SELECT voucher_series_labels FROM public.company_settings WHERE company_id = :c"), {"c": company_id})).scalar_one()


# ── voucher_series_labels_valid ──────────────────────────────────────────────────────────────────────────────────


async def test_accepts_the_empty_map_single_letter_keys_and_names_of_1_to_40_characters(session: AsyncSession) -> None:
  row = (
    (
      await session.execute(
        text("""
        SELECT public.voucher_series_labels_valid('{}'::jsonb) AS empty,
               public.voucher_series_labels_valid('{"L":"Lön","N":"Utlägg"}'::jsonb) AS good,
               public.voucher_series_labels_valid(('{"L":"' || repeat('x', 40) || '"}')::jsonb) AS max
      """)
      )
    )
    .mappings()
    .one()
  )
  assert dict(row) == {"empty": True, "good": True, "max": True}


async def test_rejects_every_shape_the_zod_schema_rejects(session: AsyncSession) -> None:
  row = (
    (
      await session.execute(
        text("""
        SELECT public.voucher_series_labels_valid('{"l":"Lön"}'::jsonb) AS lowercase_key,
               public.voucher_series_labels_valid('{"AB":"Lön"}'::jsonb) AS two_letter_key,
               public.voucher_series_labels_valid('{"":"Lön"}'::jsonb) AS empty_key,
               public.voucher_series_labels_valid('{"L":""}'::jsonb) AS empty_value,
               public.voucher_series_labels_valid('{"L":"   "}'::jsonb) AS blank_value,
               public.voucher_series_labels_valid(('{"L":"' || repeat('x', 41) || '"}')::jsonb) AS too_long,
               public.voucher_series_labels_valid('{"L"\\:7}'::jsonb) AS number_value,
               public.voucher_series_labels_valid('{"L"\\:null}'::jsonb) AS null_value,
               public.voucher_series_labels_valid('[]'::jsonb) AS array_map,
               public.voucher_series_labels_valid('"Lön"'::jsonb) AS scalar
      """)
      )
    )
    .mappings()
    .one()
  )
  assert all(v is False for v in row.values())


# ── company_settings.voucher_series_labels CHECK ─────────────────────────────────────────────────────────────────


async def test_defaults_to_an_empty_map_and_stores_a_valid_map(session: AsyncSession) -> None:
  company_id = await seed_settings(session)
  assert await read_labels(session, company_id) == {}

  await set_labels(session, company_id, '{"L":"Lön","N":"Utlägg"}')
  assert await read_labels(session, company_id) == {"L": "Lön", "N": "Utlägg"}


async def test_refuses_a_lowercase_or_multi_letter_key(session: AsyncSession) -> None:
  company_id = await seed_settings(session)
  await expect_rejected(session, company_id, '{"l":"Lön"}')
  await expect_rejected(session, company_id, '{"FT":"Fortnox"}')


async def test_refuses_a_blank_over_long_or_non_string_name(session: AsyncSession) -> None:
  company_id = await seed_settings(session)
  await expect_rejected(session, company_id, '{"L":""}')
  await expect_rejected(session, company_id, '{"L":"   "}')
  await expect_rejected(session, company_id, '{"L":"' + "x" * 41 + '"}')
  await expect_rejected(session, company_id, '{"L":7}')


async def test_refuses_anything_that_is_not_an_object(session: AsyncSession) -> None:
  company_id = await seed_settings(session)
  await expect_rejected(session, company_id, "[]")
  await expect_rejected(session, company_id, '"Lön"')


async def test_leaves_the_row_untouched_after_a_refused_write(session: AsyncSession) -> None:
  company_id = await seed_settings(session)
  await set_labels(session, company_id, '{"L":"Lön"}')
  await expect_rejected(session, company_id, '{"l":"fel"}')
  assert await read_labels(session, company_id) == {"L": "Lön"}
