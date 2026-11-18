# ruff: noqa: E501 (the SQL is kept as Accounted wrote it)
"""Parity of two parties python_service helpers with the SQL functions they replace, on real Postgres:

- normalize_counterparty_key (api.parties.counterparty_key): the migration's function body
  (20260722070000_normalize_counterparty_key_card_descriptors.sql), verbatim, is created in pg_temp and compared with
  the Python port over a corpus: the splinter cases of tests/pg/ledger-usage-stats-rpc.pg.test.ts "mirrors
  normalizeCounterpartyName" (that suite is reports'; its keys are asserted here too), plus dates, references, card
  descriptors, initials, months, legal forms and Swedish letters around the word boundaries.
- rot_rut_customer_outstanding (api.customers.rot_rut_outstanding): the SQL expression of
  20260907160400_rot_rut_reclaim_rpc_derive.sql against the Python function, including NULLs, öre halves and the clamp.
"""

from decimal import Decimal

import pytest
from api.customers.rot_rut_outstanding import rot_rut_customer_outstanding
from api.parties.counterparty_key import normalize_counterparty_key
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# Accounted's function, verbatim except public. -> pg_temp. (run with exec_driver_sql: no bind parameters).
NORMALIZE_COUNTERPARTY_KEY_SQL = r"""
CREATE OR REPLACE FUNCTION pg_temp.normalize_counterparty_key(raw text)
RETURNS text
LANGUAGE plpgsql
IMMUTABLE
PARALLEL SAFE
AS $$
DECLARE
  cleaned text;
  tokens text[];
  last_tok text;
  star_pos int;
  head text;
  tail text;
  head_key text;
  months constant text[] := ARRAY[
    'jan','feb','mar','apr','maj','may','jun','jul','aug','sep','sept',
    'okt','oct','nov','dec',
    'januari','februari','mars','april','juni','juli','augusti',
    'september','oktober','november','december'
  ];
  -- Mirror of PROCESSOR_STAR_PREFIXES (counterparty-templates.ts).
  processors constant text[] := ARRAY[
    'paypal','klarna','izettle','zettle','iz','sq','sp','sumup',
    'google','stripe','payu','mollie'
  ];
BEGIN
  IF raw IS NULL THEN
    RETURN '';
  END IF;

  -- stripBankNoise(): payment-rail prefixes, dates, invoice refs,
  -- trailing digit runs.
  cleaned := regexp_replace(raw, '^(BANKGIRO|SWISH|KORTKÖP|KORT[[:space:]]*KÖP|PG|BG|AUTOGIRO|PLUSGIRO)[[:space:]]*', '', 'i');
  cleaned := regexp_replace(cleaned, '\y\d{2,4}[-/]?\d{2}[-/]?\d{2}\y', '', 'g');
  cleaned := regexp_replace(cleaned, '\y[F#]?\d{4,}\S*', '', 'gi');
  cleaned := regexp_replace(cleaned, '\yINV-?\d+', '', 'gi');
  cleaned := regexp_replace(cleaned, '[[:space:]]+\d{4,}[[:space:]]*$', '', 'g');
  cleaned := btrim(cleaned);

  -- extractCardDescriptorCore(): keep the merchant segment of a card
  -- descriptor. Head unless the head is a processor prefix; then tail.
  star_pos := position('*' in cleaned);
  IF star_pos > 0 THEN
    head := btrim(substr(cleaned, 1, star_pos - 1));
    tail := btrim(substr(cleaned, star_pos + 1));
    head_key := regexp_replace(lower(head), '[^a-z0-9åäöé]', '', 'g');
    IF head_key = ANY(processors) AND tail <> '' THEN
      cleaned := tail;
    ELSIF length(head_key) >= 3 THEN
      cleaned := head;
    ELSIF tail <> '' THEN
      cleaned := tail;
    ELSE
      cleaned := head;
    END IF;
  END IF;

  -- stripTrailingNoiseTokens(): pop trailing month names and 1-2 letter
  -- all-caps initials (checked against ORIGINAL casing, before lowering);
  -- always keep at least one token.
  tokens := regexp_split_to_array(cleaned, '[[:space:]]+');
  WHILE coalesce(array_length(tokens, 1), 0) > 1 LOOP
    last_tok := tokens[array_length(tokens, 1)];
    IF lower(last_tok) = ANY(months) OR last_tok ~ '^[A-ZÅÄÖ]{1,2}$' THEN
      tokens := tokens[1:array_length(tokens, 1) - 1];
    ELSE
      EXIT;
    END IF;
  END LOOP;
  cleaned := array_to_string(tokens, ' ');

  -- normalizeMerchantName(): lowercase, strip special chars (keep Swedish
  -- letters), drop legal-form suffixes, collapse whitespace.
  cleaned := lower(cleaned);
  cleaned := regexp_replace(cleaned, '[^a-z0-9_[:space:]åäöé]', '', 'g');
  cleaned := regexp_replace(cleaned, '\y(ab|hb|kb|ek|för|stiftelse)\y', '', 'g');
  cleaned := regexp_replace(cleaned, '[[:space:]]+', ' ', 'g');
  RETURN btrim(cleaned);
END;
$$;
"""

# The splinter cases of ledger-usage-stats-rpc.pg.test.ts, with the keys the TS suite expected.
SPLINTER_CASES: list[tuple[str, str]] = [
  ("KLARNA AB 2026-07-01", "klarna"),
  ("KLARNA AB", "klarna"),
  ("SWISH KLARNA AB", "klarna"),
  ("KORTKÖP KLARNA AB", "klarna"),
  ("KORT KLARNA AB", "kort klarna"),
  ("Telia Sverige AB", "telia sverige"),
  ("ngrok JW", "ngrok"),
  ("Ngrok Mars", "ngrok"),
  ("Acme INV-123", "acme"),
  ("ANTHROPIC* CLAUDE SUB SAN FRANCISCO", "anthropic"),
  ("ANTHROPIC*CLAUDE SUB +14155551234", "anthropic"),
  ("PAYPAL *SPOTIFY", "spotify"),
  ("SQ *BLUE BOTTLE COFFEE", "blue bottle coffee"),
  ("AMZN MKTP SE*A12B34CD5", "amzn mktp"),
  ("SEB", "seb"),
]

PARITY_CORPUS: list[str] = [
  *(raw for raw, _ in SPLINTER_CASES),
  "",
  "   ",
  "BANKGIRO 5050-1055 Fortnox AB",
  "BG Vattenfall AB 20260115",
  "PG Skatteverket 26-01-15",
  "AUTOGIRO Telia Sverige AB 2026/01/15",
  "PLUSGIRO Elbolaget HB",
  "KORT KÖP ICA Maxi Lund",
  "kortköp ica nära",
  "Faktura F12345 Leverantör AB",
  "Betalning #998877 Kund KB",
  "Kontorsmaterial 1234567",
  "Hyra jan",
  "Hyra Januari",
  "Lön December",
  "Spotify AB Sept",
  "Ölbryggeriet Åre AB",
  "Åbro Bryggeri AB",
  "Föreningen för Öppna Data",
  "Stiftelse Lunds Nation",
  "Ek förening Konsum",
  "ABBA Musik AB",
  "Café Éclair AB",
  "IZ *Kaffebaren Malmö",
  "ZETTLE_*Frisören",
  "GOOGLE *YouTubePremium",
  "*ONLYSTAR",
  "AB*",
  "X* Y",
  "Stripe Payments Europe Ltd",
  "Hetzner Online GmbH 2026-02-01 INV-2026001",
  "AWS EMEA SARL aws.amazon.co",
  "Bolagsverket 556677-8899",
  "Swish Anna Andersson 0701234567",
  "Q8 Bensin Å",
  "Mat & Dryck AB ÅÄ",
  "Tåg SJ AB OKT",
  "Åhléns City",
  "123456",
  "SL Access 2026-03-04 12345",
  "Apple.com/bill ITUNES.COM",
  "Klarna*Zalando SE 2026-04-02",
  "Ab Ab Ab",
  "ÅB12345 Leverans",
  "Lager4567 Ö",
  "Kaffe-AB Göteborg",
]

# Where Accounted's SQL and TS already disagreed: Postgres' \y counts å/ä/ö as word characters, JavaScript's ASCII \b
# does not, so a legal-form word glued to a Swedish letter is stripped by the TS (and so by Fortknox) but kept by the
# SQL. Fortknox keeps the one TS-mirror implementation (DECISIONS 2026-11-17); these pin the difference.
# raw -> (Accounted SQL key, Fortknox key)
KNOWN_DIVERGENCES: dict[str, tuple[str, str]] = {
  "Firma Öab": ("firma öab", "firma ö"),
  "Åkeri ABÖ": ("åkeri abö", "åkeri ö"),
}


class TestNormalizeCounterpartyKey:
  async def test_mirrors_normalize_counterparty_name_for_the_splinter_cases(self) -> None:
    for raw, key in SPLINTER_CASES:
      assert normalize_counterparty_key(raw) == key, raw
    assert normalize_counterparty_key(None) == ""

  async def test_matches_the_sql_function_body(self, session: AsyncSession) -> None:
    await (await session.connection()).exec_driver_sql(NORMALIZE_COUNTERPARTY_KEY_SQL)
    mismatches: list[tuple[str | None, str, str]] = []
    for raw in [*PARITY_CORPUS, None]:
      sql = (await session.execute(text("SELECT pg_temp.normalize_counterparty_key(CAST(:raw AS text))"), {"raw": raw})).scalar_one()
      py = normalize_counterparty_key(raw)
      if sql != py:
        mismatches.append((raw, sql, py))
    assert mismatches == []
    for raw, (sql_key, py_key) in KNOWN_DIVERGENCES.items():
      assert (await session.execute(text("SELECT pg_temp.normalize_counterparty_key(CAST(:raw AS text))"), {"raw": raw})).scalar_one() == sql_key
      assert normalize_counterparty_key(raw) == py_key


OUTSTANDING_CASES: list[tuple[str | None, str | None, str | None, str | None]] = [
  ("10000.00", "0", "3000.00", "0"),
  ("10000.00", "7000.00", "3000.00", "0"),
  ("10000.00", "7000.00", "3000.00", "3000.00"),
  ("10000.00", "8000.00", "3000.00", "0"),
  (None, None, None, None),
  ("100", None, None, None),
  (None, "50", None, "10"),
  ("0.005", None, None, None),
  ("0.015", None, None, None),
  ("1.004", None, None, None),
  ("-0.004", None, None, None),
  ("-0.005", None, None, None),
  ("1000.125", "0.12", "0", "0.001"),
  ("1234.5678", "34.5678", "100.005", "0"),
]


class TestRotRutCustomerOutstanding:
  async def test_matches_the_sql_expression(self, session: AsyncSession) -> None:
    for total, paid, deduction, reclaimed in OUTSTANDING_CASES:
      expected = (
        await session.execute(
          text(
            "SELECT GREATEST(0, ROUND((COALESCE(CAST(:t AS numeric), 0) - COALESCE(CAST(:p AS numeric), 0) - COALESCE(CAST(:d AS numeric), 0) + COALESCE(CAST(:r AS numeric), 0))::numeric, 2))"
          ),
          {"t": total, "p": paid, "d": deduction, "r": reclaimed},
        )
      ).scalar_one()
      got = rot_rut_customer_outstanding(*(None if v is None else Decimal(v) for v in (total, paid, deduction, reclaimed)))
      assert got == expected, (total, paid, deduction, reclaimed, expected, got)

  async def test_clamps_at_zero_and_rounds_half_away_from_zero(self) -> None:
    assert rot_rut_customer_outstanding(Decimal("100"), Decimal("200"), None, None) == Decimal(0)
    assert rot_rut_customer_outstanding(Decimal("0.005"), None, None, None) == Decimal("0.01")
    assert rot_rut_customer_outstanding(Decimal("10000.00"), Decimal("7000.00"), Decimal("3000.00"), Decimal("3000.00")) == Decimal("3000.00")
