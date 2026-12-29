"""Article register column detection (port of src/lib/import/articles/column-detector.ts). The keywords cover the export
headers of Fortnox, Visma and Bokio, so their files map themselves. Headers only: a register file always has a header row."""

from collections.abc import Sequence

from api.sie.articles.types import DetectedArticleColumns
from api.sie.shared.column_utils import EXTERNAL_NUMBER_KEYWORDS, find_column

NAME_KEYWORDS = (
  "benämning",
  "benamning",
  "artikelnamn",
  "artikel namn",
  "namn",
  "name",
  "produktnamn",
  "produkt namn",
  "product name",
  "article name",
  "beskrivning",
  "description",
  "title",
)
NAME_EN_KEYWORDS = ("engelska", "english", "name en", "name english", "name_english", "engelskt namn", "benämning engelska")
# Bare 'kod' and 'code' are left out: they collide with Fortnox's "Momskod", a VAT column.
ARTICLE_NUMBER_KEYWORDS = ("artikelnummer", "artikelnr", "artnr", "art nr", "art no", "artikelkod", "article code", "sku", "nummer", "number")
TYPE_KEYWORDS = ("typ", "type", "artikeltyp", "article type", "varutyp")
UNIT_KEYWORDS = ("enhet", "unit", "enh", "uom", "måttenhet", "mattenhet")
VAT_RATE_KEYWORDS = ("momssats", "momskod", "moms %", "moms", "momsprocent", "vat rate", "vat code", "vat %", "vat", "tax rate")
REVENUE_ACCOUNT_KEYWORDS = (
  "försäljningskonto",
  "forsaljningskonto",
  "intäktskonto",
  "intaktskonto",
  "bokföringskonto",
  "bokforingskonto",
  "sales account",
  "revenue account",
  "kontering",
  "coding",
  "konto",
  "account",
)
COST_PRICE_KEYWORDS = ("inköpspris", "inkopspris", "självkostnad", "sjalvkostnad", "kostpris", "kostnadspris", "purchase price", "cost price", "cost")
PRICE_KEYWORDS = (
  "försäljningspris",
  "forsaljningspris",
  "pris exkl moms",
  "pris exkl. moms",
  "à-pris",
  "a-pris",
  "apris",
  "styckpris",
  "nettopris",
  "net price",
  "unit price",
  "pris",
  "price",
  "belopp",
  "sales price",
)
EAN_KEYWORDS = ("ean", "ean-kod", "streckkod", "gtin", "barcode")
HOUSEWORK_KEYWORDS = ("rot/rut", "rot rut", "arbetstyp", "husarbete", "housework", "rot", "rut")
NOTES_KEYWORDS = ("anteckning", "anteckningar", "kommentar", "kommentarer", "comment", "notes", "note", "övrigt", "ovrigt")
# "Valuta" is what our own register export writes (#1166).
CURRENCY_KEYWORDS = ("valuta", "valutakod", "currency", "currency code")


def detect_article_columns(headers: Sequence[str]) -> DetectedArticleColumns:
  """detectArticleColumns. The order matters, since a claimed column is out for the rest: EAN before the article number
  ("EAN-nummer"), the prices before VAT ("Pris exkl moms"), the English name before the name, and the generic name last."""
  taken: set[int] = set()
  name_en_col = find_column(headers, NAME_EN_KEYWORDS, taken)
  ean_col = find_column(headers, EAN_KEYWORDS, taken)
  currency_col = find_column(headers, CURRENCY_KEYWORDS, taken)
  article_number_col = find_column(headers, ARTICLE_NUMBER_KEYWORDS, taken)
  revenue_account_col = find_column(headers, REVENUE_ACCOUNT_KEYWORDS, taken)
  cost_price_col = find_column(headers, COST_PRICE_KEYWORDS, taken)
  price_col = find_column(headers, PRICE_KEYWORDS, taken)
  vat_rate_col = find_column(headers, VAT_RATE_KEYWORDS, taken)
  type_col = find_column(headers, TYPE_KEYWORDS, taken)
  unit_col = find_column(headers, UNIT_KEYWORDS, taken)
  housework_type_col = find_column(headers, HOUSEWORK_KEYWORDS, taken)
  notes_col = find_column(headers, NOTES_KEYWORDS, taken)
  name_col = find_column(headers, NAME_KEYWORDS, taken, reject=EXTERNAL_NUMBER_KEYWORDS)

  # The name is required; every other column found adds to it.
  matched = sum(c is not None for c in (article_number_col, price_col, vat_rate_col, unit_col, revenue_account_col, type_col))
  confidence = 0.55 + min(matched, 6) * 0.075 if name_col is not None else 0
  return {
    "name_col": name_col or 0,
    "article_number_col": article_number_col,
    "name_en_col": name_en_col,
    "type_col": type_col,
    "unit_col": unit_col,
    "price_col": price_col,
    "currency_col": currency_col,
    "vat_rate_col": vat_rate_col,
    "revenue_account_col": revenue_account_col,
    "cost_price_col": cost_price_col,
    "ean_col": ean_col,
    "housework_type_col": housework_type_col,
    "notes_col": notes_col,
    "confidence": min(confidence, 1),
  }
