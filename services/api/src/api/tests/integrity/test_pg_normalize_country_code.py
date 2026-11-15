"""Port of tests/pg/normalize-country-code.pg.test.ts (migration 20260903173000: customers.country and
suppliers.country are ISO 3166-1 alpha-2, #2025, #2028).

The SQL function public.normalize_country_code() is dropped in Fortknox (db_objects disposition drop: it was the
twin of lib/vat/country-codes.ts normalizeCountryCode, used only by the one-time backfill), so its three cases run
the same inputs against vat's Python port and wait on that stub. The column cases run against the baseline.
"""

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def normalize(value: str | None) -> str | None:
  from api.vat.service import normalize_country_code

  return normalize_country_code(value)


@pytest.mark.needs_stub("api.vat.service.normalize_country_code")
class TestNormalizeCountryCode:
  def test_passes_codes_through_uppercased_and_maps_el_uk(self) -> None:
    assert normalize("SE") == "SE"
    assert normalize("de") == "DE"
    assert normalize(" no ") == "NO"
    assert normalize("EL") == "GR"
    assert normalize("UK") == "GB"

  def test_maps_the_swedish_and_english_names_the_form_and_the_v1_api_wrote(self) -> None:
    assert normalize("Sweden") == "SE"
    assert normalize("Sverige") == "SE"
    assert normalize("GERMANY") == "DE"
    assert normalize("Tyskland") == "DE"
    assert normalize("Deutschland") == "DE"
    assert normalize("  Nederländerna ") == "NL"
    assert normalize("United States of America") == "US"
    assert normalize("U.S.A.") == "US"
    assert normalize("Grekland") == "GR"

  def test_returns_null_for_empty_input_and_names_it_does_not_know(self) -> None:
    assert normalize(None) is None
    assert normalize("") is None
    assert normalize("   ") is None
    assert normalize("Atlantis") is None
    assert normalize("S") is None
    assert normalize("SWE") is None
    # The two leading characters of a prefix-less VAT number (backfill step 4).
    assert normalize("81") is None


@pytest.mark.asyncio
class TestCountryColumns:
  async def test_keeps_the_pre_backfill_text_in_country_raw_on_both_tables(self, session: AsyncSession) -> None:
    rows = (
      await session.execute(
        text("""
          SELECT table_name FROM information_schema.columns
           WHERE table_schema = 'public' AND table_name IN ('customers', 'suppliers') AND column_name = 'country_raw'
           ORDER BY table_name
        """)
      )
    ).scalars()
    assert list(rows) == ["customers", "suppliers"]

  async def test_defaults_country_to_the_code_se_on_both_tables(self, session: AsyncSession) -> None:
    defaults = (
      await session.execute(
        text("""
          SELECT column_default FROM information_schema.columns
           WHERE table_schema = 'public' AND table_name IN ('customers', 'suppliers') AND column_name = 'country'
           ORDER BY table_name
        """)
      )
    ).scalars()
    values = list(defaults)
    assert len(values) == 2
    for value in values:
      assert "'SE'" in value
