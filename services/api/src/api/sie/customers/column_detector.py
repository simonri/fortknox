"""Finds the customer register's columns by header (port of src/lib/import/customers/column-detector.ts). Headers only: a
register file always has them, and the columns vary too much to guess from the data."""

import math
from collections.abc import Sequence

from api.sie.customers.types import DetectedCustomerColumns
from api.sie.shared.column_utils import EXTERNAL_NUMBER_KEYWORDS, find_column, find_column_match

NAME_KEYWORDS = ("kundnamn", "kund namn", "namn", "name", "kund", "customer", "customer name", "företag", "foretag", "company", "företagsnamn", "foretagsnamn")
# Whole forms only: a bare "nummer" would take Organisationsnummer, Telefonnummer or Postnummer.
CUSTOMER_NUMBER_KEYWORDS = ("kundnummer", "kundnr", "kund nr", "kund id", "kundid", "customer number", "customer no", "customer nr", "customer id")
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
  "corporate identity number",
  "corporate identity no",
  "corporate identity",
  "company registration number",
)
# A yes/no "is this a private person" column (Spiris: IsPrivatePerson), whose cells are a flag, not a type name.
PRIVATE_PERSON_FLAG_KEYWORDS = ("is private person", "private person", "privatperson", "privat person")
CUSTOMER_TYPE_KEYWORDS = ("kundtyp", "kund typ", "typ", "type", "customer type", "customer_type", *PRIVATE_PERSON_FLAG_KEYWORDS)
EMAIL_KEYWORDS = ("epost", "e post", "email", "mail", "e mail", "e-post", "e-postadress")
PHONE_KEYWORDS = ("telefon", "tel", "phone", "mobil", "mobile", "telefonnummer", "telephone", "phone number")
# The customer record holds the invoice address: a delivery address, or a web address, never fills it.
DELIVERY_ADDRESS_KEYWORDS = (
  "delivery",
  "leverans",
  "leveransadress",
  "leveransort",
  "leveranspostnummer",
  "leveranspostnr",
  "leveransland",
  "shipping",
  "ship to",
)
ADDRESS_REJECT_KEYWORDS = (*DELIVERY_ADDRESS_KEYWORDS, "www", "web", "webb", "url", "website", "hemsida")
ADDRESS_LINE1_KEYWORDS = (
  "adress",
  "address",
  "gatuadress",
  "street",
  "gata",
  "address line 1",
  "address1",
  "adressrad 1",
  "adress 1",
  "postadress",
  "postadress 1",
  "fakturaadress",
  "fakturaadress 1",
  "invoice address",
  "invoice address 1",
)
# "co" is two characters, so it matches as a whole word only ("C/O"), not inside "Country".
ADDRESS_LINE2_KEYWORDS = ("address line 2", "address2", "adressrad 2", "adress 2", "c o", "co", "postadress 2", "fakturaadress 2", "invoice address 2")
POSTAL_CODE_KEYWORDS = ("postnr", "postnummer", "postal code", "postal_code", "zip", "zip code")
CITY_KEYWORDS = ("ort", "stad", "city", "postort")
COUNTRY_KEYWORDS = ("land", "country")
# "vat" too is a whole word only: it sits inside "Privat".
VAT_NUMBER_KEYWORDS = ("vat", "vatnr", "vat nr", "vat no", "vat number", "momsnummer", "momsregistreringsnummer", "momsregnr", "momsnr", "moms nr")
PAYMENT_TERMS_KEYWORDS = ("betalningsvillkor", "betalvillkor", "payment terms", "kredittid", "kreditdagar", "dagar", "förfallodagar", "forfallodagar")
NOTES_KEYWORDS = ("anteckning", "anteckningar", "notes", "kommentar", "kommentarer", "comment", "note", "beskrivning")


def detect_customer_columns(headers: Sequence[str]) -> DetectedCustomerColumns:
  """detectCustomerColumns. The order matters, since a claimed column is out for the rest: the name first (never a record
  number), and address line 2 before line 1, as "Address line 2" also holds the whole word "address"."""
  taken: set[int] = set()
  name = find_column_match(headers, NAME_KEYWORDS, taken, reject=EXTERNAL_NUMBER_KEYWORDS)
  customer_number_col = find_column(headers, CUSTOMER_NUMBER_KEYWORDS, taken)
  org_number_col = find_column(headers, ORG_NUMBER_KEYWORDS, taken)
  customer_type_col = find_column(headers, CUSTOMER_TYPE_KEYWORDS, taken)
  email_col = find_column(headers, EMAIL_KEYWORDS, taken)
  phone_col = find_column(headers, PHONE_KEYWORDS, taken)
  address_line2_col = find_column(headers, ADDRESS_LINE2_KEYWORDS, taken, reject=ADDRESS_REJECT_KEYWORDS)
  address_line1_col = find_column(headers, ADDRESS_LINE1_KEYWORDS, taken, reject=ADDRESS_REJECT_KEYWORDS)
  postal_code_col = find_column(headers, POSTAL_CODE_KEYWORDS, taken, reject=DELIVERY_ADDRESS_KEYWORDS)
  city_col = find_column(headers, CITY_KEYWORDS, taken, reject=DELIVERY_ADDRESS_KEYWORDS)
  country_col = find_column(headers, COUNTRY_KEYWORDS, taken, reject=DELIVERY_ADDRESS_KEYWORDS)
  vat_number_col = find_column(headers, VAT_NUMBER_KEYWORDS, taken)
  payment_terms_col = find_column(headers, PAYMENT_TERMS_KEYWORDS, taken)
  notes_col = find_column(headers, NOTES_KEYWORDS, taken)

  # The name is required; every other column found adds to it.
  confidence = 0.0
  if name is not None:
    others = (org_number_col, email_col, phone_col, address_line1_col, postal_code_col, city_col, vat_number_col, payment_terms_col)
    confidence = 0.55 + min(sum(column is not None for column in others), 6) * 0.075
    # "Kundregister" through "kund" is a guess: below the 0.8 gate, so the user confirms the column.
    if name.tier == "substring":
      confidence = min(confidence, 0.75)
  return {
    # -1 when no header looks like a name: the mapping step is then shown instead of column 0 being taken for it.
    "name_col": name.index if name else -1,
    "customer_number_col": customer_number_col,
    "org_number_col": org_number_col,
    "customer_type_col": customer_type_col,
    "email_col": email_col,
    "phone_col": phone_col,
    "address_line1_col": address_line1_col,
    "address_line2_col": address_line2_col,
    "postal_code_col": postal_code_col,
    "city_col": city_col,
    "country_col": country_col,
    "vat_number_col": vat_number_col,
    "payment_terms_col": payment_terms_col,
    "notes_col": notes_col,
    "confidence": min(math.floor(confidence * 100 + 0.5) / 100, 1),
  }
