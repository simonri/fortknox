"""The Peppol side of the one reading (api.documents.reading): the archive row's UBL-JSON parsed and mapped exactly as the
delivery mapped it into the Inkorg, so the reading's xml values line up with the item's own
(src/lib/invoices/peppol-reading.ts). Passed in by the reading's callers outside the documents package, which may not
import this one. Owned by invoicing (invoicing.api.25); the value was copied in for GET /items/{id}?include=reading
(purchasing.delta.06)."""

from api.documents.reading.load import PeppolReader
from api.invoices.peppol_inbound_ubl import parse_ubl_json_document
from api.invoices.peppol_inbox_delivery import peppol_document_to_extraction

peppol_reader = PeppolReader(parse=parse_ubl_json_document, to_extraction=peppol_document_to_extraction)
