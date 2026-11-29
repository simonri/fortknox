"""invoicing.api.09 against Node (fixtures from docs/port/tools/parity/record_invoicing_api09.py): the inbound UBL-JSON
reader together with the inbox extraction it feeds (peppol-inbound-ubl.ts parseUblJsonDocument and
peppol-inbox-delivery.ts peppolDocumentToExtraction, over seeded messages in both renderings), and the receiving
participant derivation (peppol-registration.ts preparePeppolParticipant)."""

import dataclasses
import re
from decimal import Decimal
from typing import Any

from api.invoices.peppol_inbound_ubl import parse_ubl_json_document
from api.invoices.peppol_inbox_delivery import peppol_document_to_extraction
from api.invoices.peppol_registration import prepare_peppol_participant
from api.tests.parity.conftest import UNDEFINED

_SNAKE = re.compile(r"_([a-z0-9])")


def _camel(value: Any) -> Any:
  """A reader dataclass as the TS object: camelCase keys, nested dataclasses and lists converted."""
  if dataclasses.is_dataclass(value) and not isinstance(value, type):
    return {_SNAKE.sub(lambda m: m[1].upper(), f.name): _camel(getattr(value, f.name)) for f in dataclasses.fields(value)}
  if isinstance(value, list):
    return [_camel(item) for item in value]
  return value


def _js_message(value: Any) -> Any:
  """The recorded message as JSON.parse hands it to the reader: numbers are doubles (the fixture reads them as
  Decimal), and the encoding's undefined is an absent key (JSON input has none)."""
  if isinstance(value, Decimal):
    return float(value)
  if isinstance(value, dict):
    return {k: _js_message(v) for k, v in value.items() if v is not UNDEFINED}
  if isinstance(value, list):
    return [_js_message(v) for v in value]
  return value


def test_peppol_inbound_extraction(parity_fixture, assert_parity) -> None:
  """parseUblJsonDocument + peppolDocumentToExtraction over 2,541 messages (the Qvalia sandbox invoice, seeded xml2js
  and OASIS documents, non-UBL input): every field the reader returns, the warnings in order, and the inbox
  extraction's amounts (Number(text) as Decimal of the double, roundOre of the double products)."""

  def run(message: Any) -> dict[str, Any]:
    document = parse_ubl_json_document(message)
    return {"document": _camel(document), "extraction": peppol_document_to_extraction(document) if document is not None else None}

  assert_parity(run, parity_fixture("invoicing/peppol_inbound_extraction.expected.json.gz"), args=lambda a: [_js_message(a[0])])


def test_prepare_peppol_participant(parity_fixture, assert_parity) -> None:
  """preparePeppolParticipant over 1,500 seeded settings: org numbers and personnummer in every shape (10 and 12
  digits, the 16 prefix, centuries 19/20, hyphens, blanks), every entity type and blank names, cities and VAT
  numbers."""

  def run(company_settings: dict[str, Any]) -> dict[str, Any]:
    prepared = prepare_peppol_participant(company_settings)
    if not prepared.ok:
      return {"ok": False, "code": prepared.code}
    return {"ok": True, "participant": _camel(prepared.participant), "businessCard": _camel(prepared.business_card)}

  assert_parity(run, parity_fixture("invoicing/prepare_peppol_participant.expected.json.gz"))
