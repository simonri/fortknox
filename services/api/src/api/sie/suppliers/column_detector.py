"""Finds the supplier register's columns by header (port of src/lib/import/suppliers/column-detector.ts)."""

import math
from collections.abc import Sequence

from api.sie.shared.column_utils import EXTERNAL_NUMBER_KEYWORDS, find_column, find_column_match
from api.sie.suppliers.types import DetectedSupplierColumns

NAME_KEYWORDS = (
  "leverantörsnamn",
  "leverantorsnamn",
  "leverantör",
  "leverantor",
  "namn",
  "name",
  "supplier",
  "supplier name",
  "företag",
  "foretag",
  "company",
  "vendor",
)
ORG_NUMBER_KEYWORDS = (
  "orgnr",
  "org nr",
  "orgnummer",
  "org nummer",
  "organisationsnummer",
  "organisationsnr",
  "org",
  "personnr",
  "personnummer",
  "org number",
  "organization number",
  "organisation number",
  # Visma's and Spiris' English exports.
  "corporate identity number",
  "corporate identity no",
  "corporate identity",
  "company registration number",
)
SUPPLIER_TYPE_KEYWORDS = ("leverantörstyp", "leverantorstyp", "typ", "type", "supplier type", "supplier_type")
EMAIL_KEYWORDS = ("epost", "e post", "email", "mail", "e mail", "e-post")
PHONE_KEYWORDS = ("telefon", "tel", "phone", "mobil", "mobile", "telefonnummer")
ADDRESS_LINE1_KEYWORDS = ("adress", "address", "gatuadress", "street", "gata", "address line 1", "address1", "adressrad 1", "adress 1")
# "co" is two characters, so it matches as a whole word only ("C/O"), not inside "Country".
ADDRESS_LINE2_KEYWORDS = ("address line 2", "address2", "adressrad 2", "adress 2", "c o", "co")
POSTAL_CODE_KEYWORDS = ("postnr", "postnummer", "postal code", "postal_code", "zip", "zip code")
CITY_KEYWORDS = ("ort", "stad", "city", "postort")
COUNTRY_KEYWORDS = ("land", "country")
# "vat" too is a whole word only: it sits inside "Privat".
VAT_NUMBER_KEYWORDS = ("vat", "vatnr", "vat nr", "vat no", "vat number", "momsnummer", "momsregistreringsnummer", "momsregnr", "momsnr", "moms nr")
BANKGIRO_KEYWORDS = ("bankgiro", "bg", "bgnr", "bg nr", "bankgironr", "bankgironummer")
PLUSGIRO_KEYWORDS = ("plusgiro", "pg", "pgnr", "pg nr", "postgiro", "plusgironummer")
BANK_ACCOUNT_KEYWORDS = ("bankkonto", "kontonummer", "bank account", "bank_account", "clearing")
IBAN_KEYWORDS = ("iban", "iban nr")
BIC_KEYWORDS = ("bic", "swift", "swift code", "bic code")
PAYMENT_TERMS_KEYWORDS = ("betalningsvillkor", "betalvillkor", "payment terms", "kredittid", "kreditdagar", "dagar", "förfallodagar", "forfallodagar")
CURRENCY_KEYWORDS = ("valuta", "currency", "curr")
NOTES_KEYWORDS = ("anteckning", "anteckningar", "notes", "kommentar", "kommentarer", "comment", "note", "beskrivning")


def detect_supplier_columns(headers: Sequence[str]) -> DetectedSupplierColumns:
  """detectSupplierColumns. The order matters, since a claimed column is out for the rest: the name first (never a record
  number), and address line 2 before line 1, as "Address line 2" also holds the whole word "address"."""
  taken: set[int] = set()
  name = find_column_match(headers, NAME_KEYWORDS, taken, reject=EXTERNAL_NUMBER_KEYWORDS)
  org_number_col = find_column(headers, ORG_NUMBER_KEYWORDS, taken)
  supplier_type_col = find_column(headers, SUPPLIER_TYPE_KEYWORDS, taken)
  email_col = find_column(headers, EMAIL_KEYWORDS, taken)
  phone_col = find_column(headers, PHONE_KEYWORDS, taken)
  address_line2_col = find_column(headers, ADDRESS_LINE2_KEYWORDS, taken)
  address_line1_col = find_column(headers, ADDRESS_LINE1_KEYWORDS, taken)
  postal_code_col = find_column(headers, POSTAL_CODE_KEYWORDS, taken)
  city_col = find_column(headers, CITY_KEYWORDS, taken)
  country_col = find_column(headers, COUNTRY_KEYWORDS, taken)
  vat_number_col = find_column(headers, VAT_NUMBER_KEYWORDS, taken)
  bankgiro_col = find_column(headers, BANKGIRO_KEYWORDS, taken)
  plusgiro_col = find_column(headers, PLUSGIRO_KEYWORDS, taken)
  bank_account_col = find_column(headers, BANK_ACCOUNT_KEYWORDS, taken)
  iban_col = find_column(headers, IBAN_KEYWORDS, taken)
  bic_col = find_column(headers, BIC_KEYWORDS, taken)
  payment_terms_col = find_column(headers, PAYMENT_TERMS_KEYWORDS, taken)
  default_currency_col = find_column(headers, CURRENCY_KEYWORDS, taken)
  notes_col = find_column(headers, NOTES_KEYWORDS, taken)

  # The name is required; every other column found adds to it.
  confidence = 0.0
  if name is not None:
    others = (
      org_number_col,
      email_col,
      phone_col,
      address_line1_col,
      postal_code_col,
      city_col,
      vat_number_col,
      bankgiro_col,
      iban_col,
      payment_terms_col,
    )
    confidence = 0.55 + min(sum(column is not None for column in others), 6) * 0.075
    # "Leverantörsuppgifter" through "leverantör" is a guess: below the 0.8 gate, so the user confirms the column.
    if name.tier == "substring":
      confidence = min(confidence, 0.75)
  return {
    # -1 when no header looks like a name: the mapping step is then shown instead of column 0 being taken for it.
    "name_col": name.index if name else -1,
    "org_number_col": org_number_col,
    "supplier_type_col": supplier_type_col,
    "email_col": email_col,
    "phone_col": phone_col,
    "address_line1_col": address_line1_col,
    "address_line2_col": address_line2_col,
    "postal_code_col": postal_code_col,
    "city_col": city_col,
    "country_col": country_col,
    "vat_number_col": vat_number_col,
    "bankgiro_col": bankgiro_col,
    "plusgiro_col": plusgiro_col,
    "bank_account_col": bank_account_col,
    "iban_col": iban_col,
    "bic_col": bic_col,
    "payment_terms_col": payment_terms_col,
    "default_currency_col": default_currency_col,
    "notes_col": notes_col,
    "confidence": min(math.floor(confidence * 100 + 0.5) / 100, 1),
  }
