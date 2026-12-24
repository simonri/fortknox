"""Port of src/lib/invoices/__tests__/branding-constants.test.ts (7 cases): the defaults, the colour format and the text
lengths of Inställningar > Fakturor agree with the database columns and the settings save."""

from typing import Any

import pytest
from api.common.api_schemas.settings import UpdateSettingsSchema
from api.common.zod import safe_parse
from api.invoices.pdf_parts import (
  DEFAULT_INVOICE_ACCENT_COLOR,
  DEFAULT_INVOICE_PRIMARY_COLOR,
  INVOICE_FOOTER_TEXT_MAX_LENGTH,
  INVOICE_HEADER_TEXT_MAX_LENGTH,
  InvoiceBranding,
  normalize_invoice_color,
  resolve_branding,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def saves(**values: Any) -> bool:
  return safe_parse(UpdateSettingsSchema, values).success


class TestInvoiceBrandingDefaults:
  @pytest.mark.asyncio
  async def test_are_the_database_column_defaults(self, session: AsyncSession) -> None:
    rows = await session.execute(
      text("""
        SELECT column_name, column_default FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = 'company_settings' AND column_name IN ('invoice_primary_color', 'invoice_accent_color')
      """)
    )
    assert {row.column_name: row.column_default for row in rows} == {
      "invoice_primary_color": f"'{DEFAULT_INVOICE_PRIMARY_COLOR}'::text",
      "invoice_accent_color": f"'{DEFAULT_INVOICE_ACCENT_COLOR}'::text",
    }

  def test_are_what_the_pdf_prints_when_nothing_is_set(self) -> None:
    resolved = resolve_branding(InvoiceBranding())
    assert (resolved.primary_color, resolved.accent_color) == (DEFAULT_INVOICE_PRIMARY_COLOR, DEFAULT_INVOICE_ACCENT_COLOR)


class TestNormalizeInvoiceColor:
  def test_takes_a_hex_code_with_or_without_the_hash_in_lower_case(self) -> None:
    assert normalize_invoice_color("#C2410C") == "#c2410c"
    assert normalize_invoice_color(" c2410c ") == "#c2410c"

  def test_refuses_what_the_column_constraint_refuses(self) -> None:
    assert [normalize_invoice_color(c) for c in ("#abc", "#c2410c0", "red", "")] == [None] * 4

  def test_gives_only_values_the_settings_save_accepts(self) -> None:
    for value in ("#C2410C", "c2410c", "#000000"):
      color = normalize_invoice_color(value)
      assert color is not None
      assert saves(invoice_primary_color=color)
      assert saves(invoice_accent_color=color)


class TestHeaderAndFooterLine:
  def test_accepts_the_length_the_settings_fields_allow_and_no_more(self) -> None:
    header = "a" * INVOICE_HEADER_TEXT_MAX_LENGTH
    footer = "a" * INVOICE_FOOTER_TEXT_MAX_LENGTH
    assert saves(invoice_header_text=header)
    assert saves(invoice_footer_text=footer)
    assert not saves(invoice_header_text=f"{header}a")
    assert not saves(invoice_footer_text=f"{footer}a")

  def test_clears_with_null(self) -> None:
    assert saves(invoice_header_text=None, invoice_footer_text=None)
