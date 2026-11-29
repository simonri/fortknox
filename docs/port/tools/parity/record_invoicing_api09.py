"""Re-record the invoicing.api.09 parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                              # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_invoicing_api09.py  # writes the fixtures below

Fixtures (under invoicing/):
  peppol_inbound_extraction.expected.json.gz
    TS:     invoicing_peppol_inbound_oracle.ts#readAndExtract (peppol-inbound-ubl.ts parseUblJsonDocument, then
            peppol-inbox-delivery.ts peppolDocumentToExtraction)
    Python: api.invoices.peppol_inbound_ubl.parse_ubl_json_document + api.invoices.peppol_inbox_delivery.peppol_document_to_extraction
  prepare_peppol_participant.expected.json.gz
    TS:     src/lib/invoices/peppol-registration.ts#preparePeppolParticipant
    Python: api.invoices.peppol_registration.prepare_peppol_participant

The UBL messages are seeded in both renderings (xml2js: prefixed keys, arrays, attributes under `$`; OASIS: bare keys,
attributes beside `_`), as Invoice and CreditNote envelopes, lists and bare roots, with number texts StringToNumber
reads in every way (decimal commas, inner spaces, exponents, 0x/0o/0b, signs, Infinity, overflow, junk), numeric `_`
values, sub-öre prices times fractional quantities, missing line amounts, fractional VAT percents, non-zero payable
rounding, giro numbers of 7, 8 and other lengths, IBANs with spaces and BICs, endpoint schemes that are and are not
ICD codes, foreign and Swedish parties, billing references and embedded attachments; plus non-UBL input. The
participant cases cover org numbers and personnummer in every shape, every entity type and blank names.

The parity copy must be at the pinned commit (b0b481b9d): every recorded case carries the copy's source_rev.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/invoicing"
SEED = 20261124

NUMBER_TEXTS = [
  "100", "125.50", "112", "0", "-100", "12.5", "0.005", "1.005", "2.675", "1 234,56", "1,5", "1,234.56", "12,5,0", "1e3", "1E-2", "-1e2",
  "0x1F", "0X1f", "-0x1F", "0o17", "0b101", "0b2", "Infinity", "-Infinity", "+Infinity", "infinity", "1e400", "-1e400", "1.", ".5",
  "+.5", "-.5", "-0", "+0", "abc", "1_000", "١٢", "  42  ", "\t7\n", "1 000 000", "99.999", "0.1", "1e21", "123456789.123",
]


def num_text(rng: random.Random) -> str:
  if rng.random() < 0.35:
    return rng.choice(NUMBER_TEXTS)
  cents = rng.randint(-50_000_000, 50_000_000)
  if rng.random() < 0.3:
    return f"{cents / 1000:.3f}"
  text = f"{cents / 100:.2f}"
  return text.replace(".", ",") if rng.random() < 0.1 else text


class Style:
  """xml2js (prefixed keys, attributes under `$`) or OASIS (bare keys, attributes beside `_`)."""

  def __init__(self, rng: random.Random) -> None:
    self.rng = rng
    self.prefixed = rng.random() < 0.6

  def key(self, prefix: str, name: str) -> str:
    return f"{prefix}:{name}" if self.prefixed else name

  def text(self, value: Any, attrs: dict[str, str] | None = None) -> list[dict[str, Any]]:
    node: dict[str, Any] = {"_": value}
    if attrs:
      if self.prefixed:
        node["$"] = attrs
      else:
        node.update(attrs)
    return [node]

  def scalar(self, value: Any) -> Any:
    """Sometimes the bare scalar (ublChildren wraps it), sometimes an element node."""
    return value if self.rng.random() < 0.1 else self.text(value)

  def el(self, children: dict[str, Any]) -> list[dict[str, Any]]:
    return [children]


def maybe(rng: random.Random, p: float = 0.7) -> bool:
  return rng.random() < p


def amount_node(s: Style, rng: random.Random) -> Any:
  if rng.random() < 0.08:
    return s.text(rng.choice([100, 12.5, 0.1 + 0.2, -3, 0, 1e21]))
  return s.text(num_text(rng), {"currencyID": "SEK"} if maybe(rng, 0.5) else None)


def party(s: Style, rng: random.Random) -> dict[str, Any]:
  p: dict[str, Any] = {}
  if maybe(rng, 0.85):
    scheme = rng.choice(["0007", "0007", "0088", "0192", " 0007 ", "SE:ORGNR", "07", "9915"])
    identifier = rng.choice(["5567321707", "556732-1707", "165567321707", "16 559538-6219", "73 0000 0000 1", "--", "987 654 321", "b-AT-1234 ", "123"])
    p[s.key("cbc", "EndpointID")] = s.text(identifier, {"schemeID": scheme})
  if maybe(rng):
    p[s.key("cac", "PartyLegalEntity")] = s.el({
      s.key("cbc", "RegistrationName"): s.text(rng.choice(["Qvalia AB", "Säljare AB", "  Trimmed AB  ", ""])),
      **({s.key("cbc", "CompanyID"): s.text(rng.choice(["556016-0680", "5560160680", "165560160680", "NO987654321", "12"]))} if maybe(rng) else {}),
    })
  if maybe(rng, 0.3):
    p[s.key("cac", "PartyName")] = s.el({s.key("cbc", "Name"): s.text("Handelsnamn AB")})
  if maybe(rng, 0.5):
    schemes = [
      s.el({s.key("cbc", "CompanyID"): s.text(rng.choice(["SE556016068001", "NO987654321MVA", "DE123456789"])), s.key("cac", "TaxScheme"): s.el({s.key("cbc", "ID"): s.text(rng.choice(["VAT", "VAT", "FC"]))})})[0]
      for _ in range(rng.randint(1, 2))
    ]
    p[s.key("cac", "PartyTaxScheme")] = schemes
  if maybe(rng, 0.3):
    p[s.key("cac", "PartyIdentification")] = s.el({s.key("cbc", "ID"): s.text(rng.choice(["5560160680", "7300000000001"]))})
  if maybe(rng):
    address: dict[str, Any] = {s.key("cbc", "StreetName"): s.text("Wallingatan 33 3tr")}
    if maybe(rng, 0.3):
      address[s.key("cbc", "AdditionalStreetName")] = s.text("Box 1")
    if maybe(rng):
      address[s.key("cbc", "CityName")] = s.text("Stockholm")
    if maybe(rng):
      address[s.key("cbc", "PostalZone")] = s.text("11124")
    if maybe(rng):
      address[s.key("cac", "Country")] = s.el({s.key("cbc", "IdentificationCode"): s.text(rng.choice(["SE", "se", "NO", "DE"]))})
    p[s.key("cac", "PostalAddress")] = s.el(address)
  if maybe(rng, 0.4):
    p[s.key("cac", "Contact")] = s.el({s.key("cbc", "ElectronicMail"): s.text("help@example.test"), s.key("cbc", "Telephone"): s.text("08-123 45")})
  return p


def payment_means(s: Style, rng: random.Random) -> dict[str, Any]:
  means: dict[str, Any] = {s.key("cbc", "PaymentMeansCode"): s.text(rng.choice(["30", "58", "31"]))}
  if maybe(rng, 0.5):
    means[s.key("cbc", "PaymentID")] = s.text(rng.choice(["123456789", "OCR 55"]))
  if maybe(rng, 0.2):
    means[s.key("cbc", "PaymentDueDate")] = s.text("2026-10-01")
  if maybe(rng, 0.85):
    account_id = rng.choice(["991-2346", "5050-1055", "123456789", "4711-8", "SE45 5000 0000 0583 9825 7466", "se4550000000058398257466", "NO9386011117947", "12344321", ""])
    account: dict[str, Any] = {s.key("cbc", "ID"): s.text(account_id)}
    if maybe(rng, 0.3):
      account[s.key("cbc", "Name")] = s.text("Leverantör AB")
    if maybe(rng, 0.8):
      branch = rng.choice(["SE:BANKGIRO", "se:bankgiro", "SE:PLUSGIRO", "BBAN", "ESSESESS", "essesess", "DABASESXGBG", "NOTABIC1", "ESSESE"])
      account[s.key("cac", "FinancialInstitutionBranch")] = s.el({s.key("cbc", "ID"): s.text(branch)})
    means[s.key("cac", "PayeeFinancialAccount")] = s.el(account)
  return means


def line(s: Style, rng: random.Random, element: str) -> dict[str, Any]:
  quantity_element = "InvoicedQuantity" if element == "InvoiceLine" else "CreditedQuantity"
  ln: dict[str, Any] = {s.key("cbc", "ID"): s.text(str(rng.randint(1, 9)))}
  if maybe(rng, 0.85):
    ln[s.key("cbc", quantity_element)] = s.text(rng.choice(["1", "2", "0.5", "1.25", "3", "0", "-1", "2,5", "abc"]), {"unitCode": rng.choice(["EA", "HUR", "C62"])} if maybe(rng) else None)
  if maybe(rng, 0.7):
    ln[s.key("cbc", "LineExtensionAmount")] = amount_node(s, rng)
  if maybe(rng, 0.2):
    ln[s.key("cbc", "Note")] = s.text("Radnotering")
  if maybe(rng, 0.2):
    ln[s.key("cbc", "AccountingCost")] = s.text("4010")
  item: dict[str, Any] = {}
  if maybe(rng, 0.8):
    item[s.key("cbc", "Name")] = s.text(rng.choice(["New test item", "Rådgivning", "  ", ""]))
  if maybe(rng, 0.3):
    item[s.key("cbc", "Description")] = s.text("Beskrivning")
  if maybe(rng, 0.4):
    item[s.key("cac", "SellersItemIdentification")] = s.el({s.key("cbc", "ID"): s.text("123789")})
  if maybe(rng, 0.8):
    item[s.key("cac", "ClassifiedTaxCategory")] = s.el({
      s.key("cbc", "ID"): s.text(rng.choice(["S", "Z", "E", "AE"])),
      s.key("cbc", "Percent"): s.text(rng.choice(["25", "12", "6", "0", "12.5", "12.49", "2.5", "-0.5", "25,00"])),
    })
  ln[s.key("cac", "Item")] = s.el(item)
  if maybe(rng, 0.75):
    price = f"{rng.randint(1, 10_000_000) / rng.choice([1, 100, 1000, 10000]):.4f}".rstrip("0").rstrip(".") if maybe(rng) else num_text(rng)
    ln[s.key("cac", "Price")] = s.el({s.key("cbc", "PriceAmount"): s.text(price, {"currencyID": "SEK"} if maybe(rng, 0.5) else None)})
  return ln


def document(rng: random.Random) -> Any:
  s = Style(rng)
  kind = "Invoice" if rng.random() < 0.7 else "CreditNote"
  element = "InvoiceLine" if kind == "Invoice" else "CreditNoteLine"
  root: dict[str, Any] = {}
  if maybe(rng, 0.9):
    root[s.key("cbc", "ID")] = s.scalar(rng.choice(["20267497", "F-1", "K-9", " 77 ", ""]))
  for name, value in (("CustomizationID", "urn:cen.eu:en16931:2017#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0"), ("ProfileID", "urn:fdc:peppol.eu:2017:poacc:billing:01:1.0")):
    if maybe(rng):
      root[s.key("cbc", name)] = s.text(value)
  if maybe(rng):
    root[s.key("cbc", "IssueDate")] = s.text(rng.choice(["2026-08-21", "2026-02-30", "21/08/2026"]))
  if maybe(rng, 0.6):
    root[s.key("cbc", "DueDate")] = s.text("2026-09-20")
  root[s.key("cbc", "InvoiceTypeCode" if kind == "Invoice" else "CreditNoteTypeCode")] = s.text(rng.choice(["380", "381", "396"]))
  if maybe(rng):
    root[s.key("cbc", "DocumentCurrencyCode")] = s.text(rng.choice(["SEK", "EUR", "sek", "SEKX"]))
  if maybe(rng, 0.4):
    root[s.key("cbc", "BuyerReference")] = s.text("Test kundreferens")
  if maybe(rng, 0.3):
    root[s.key("cac", "OrderReference")] = s.el({s.key("cbc", "ID"): s.text("PO-1")})
  if maybe(rng, 0.3):
    root[s.key("cbc", "Note")] = s.text("Notering")
  if maybe(rng, 0.3):
    root[s.key("cac", "PaymentTerms")] = s.el({s.key("cbc", "Note"): s.text("30 dagar netto")})
  if kind == "CreditNote" or maybe(rng, 0.1):
    refs = rng.randint(0, 3)
    if refs:
      root[s.key("cac", "BillingReference")] = [s.el({s.key("cac", "InvoiceDocumentReference"): s.el({s.key("cbc", "ID"): s.text(f"F-{i + 1}" if i or maybe(rng) else "")})})[0] for i in range(refs)]
  if maybe(rng, 0.9):
    root[s.key("cac", "AccountingSupplierParty")] = s.el({s.key("cac", "Party"): s.el(party(s, rng))})
  if maybe(rng, 0.9):
    root[s.key("cac", "AccountingCustomerParty")] = s.el({s.key("cac", "Party"): s.el(party(s, rng)) if maybe(rng, 0.9) else []})
  means = rng.randint(0, 3)
  if means:
    root[s.key("cac", "PaymentMeans")] = [payment_means(s, rng) for _ in range(means)]
  if maybe(rng, 0.8):
    subtotals = [
      s.el({
        s.key("cbc", "TaxableAmount"): amount_node(s, rng),
        s.key("cbc", "TaxAmount"): amount_node(s, rng),
        s.key("cac", "TaxCategory"): s.el({
          s.key("cbc", "ID"): s.text(rng.choice(["S", "Z", "AE"])),
          **({s.key("cbc", "Percent"): s.text(rng.choice(["25", "12", "6", "12.5", "0"]))} if maybe(rng, 0.85) else {}),
          **({s.key("cbc", "TaxExemptionReason"): s.text("Omvänd skattskyldighet")} if maybe(rng, 0.2) else {}),
        }),
      })[0]
      for _ in range(rng.randint(0, 3))
    ]
    root[s.key("cac", "TaxTotal")] = s.el({s.key("cbc", "TaxAmount"): amount_node(s, rng), **({s.key("cac", "TaxSubtotal"): subtotals} if subtotals else {})})
  if maybe(rng, 0.9):
    totals: dict[str, Any] = {}
    for name in ("LineExtensionAmount", "TaxExclusiveAmount", "TaxInclusiveAmount", "AllowanceTotalAmount", "ChargeTotalAmount", "PrepaidAmount", "PayableRoundingAmount", "PayableAmount"):
      if maybe(rng, 0.85 if name == "PayableAmount" else 0.5):
        totals[s.key("cbc", name)] = amount_node(s, rng)
    root[s.key("cac", "LegalMonetaryTotal")] = s.el(totals)
  lines = rng.choice([0, 1, 1, 2, 3])
  root[s.key("cac", element)] = [line(s, rng, element) for _ in range(lines)]
  if maybe(rng, 0.3):
    references = []
    for _ in range(rng.randint(1, 2)):
      embedded = rng.choice(["UjBsR09E", "JVBERi0x\nLjQ=", "  ", ""])
      attachment: dict[str, Any] = {}
      if maybe(rng):
        attachment[s.key("cbc", "EmbeddedDocumentBinaryObject")] = s.text(embedded, {"mimeCode": rng.choice(["application/pdf", "APPLICATION/PDF", "image/png"]), "filename": "spec.pdf"} if maybe(rng) else None)
      if maybe(rng, 0.3):
        attachment[s.key("cac", "ExternalReference")] = s.el({s.key("cbc", "URI"): s.text("https://example.test/spec.pdf")})
      references.append(s.el({s.key("cbc", "ID"): s.text("spec"), s.key("cbc", "DocumentDescription"): s.text("Specifikation"), s.key("cac", "Attachment"): s.el(attachment)})[0])
    root[s.key("cac", "AdditionalDocumentReference")] = references
  shape = rng.random()
  if shape < 0.6:
    return {kind: root, "integrationId": "a5845a11-4e5a-4700-bca3-e670a6cd8a79"}
  if shape < 0.85:
    return {kind: [root]}
  return root  # a bare root: decided by the line element present


def junk(rng: random.Random) -> Any:
  return rng.choice([None, [], "Invoice", 12, True, {}, {"Order": {}}, {"Invoice": None}, {"Invoice": []}, {"Invoice": "x"}, {"cac:InvoiceLine": []}])


def participant(rng: random.Random) -> dict[str, Any]:
  settings: dict[str, Any] = {
    "org_number": rng.choice([
      "559538-6219", "5595386219", "16559538-6219", "165595386219", "198001011234", "20050101-1234", "555953862191", "8001011234",
      "802400-1234", "19800101-1234", "190001011234", "20121212-1212", "5512345678", "5525386219", "123", "", None, " 559538 6219 ",
      f"{rng.randint(0, 9_999_999_999):010d}", f"{rng.randint(0, 999_999_999_999):012d}",
    ]),
    "company_name": rng.choice(["Arcim Technology AB", "  Spaced AB  ", " ", "", None]),
    "vat_number": rng.choice(["SE559538621901", "SE 5595 3862 1901", "", None]),
    "city": rng.choice(["Stockholm", "  Göteborg ", " ", "", None]),
    "country": rng.choice(["SE", "se", "Sweden", "NO", "", None]),
  }
  if maybe(rng, 0.6):
    settings["entity_type"] = rng.choice(["aktiebolag", "enskild_firma", "handelsbolag", "kommanditbolag", "ideell_forening", "ekonomisk_forening", "stiftelse", "bogus", None])
  return settings


def record(module: str, export: str, cases: list[list[Any]], out_name: str) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / f"{out_name}.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
    subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(OUT / f"{out_name}.expected.json.gz")], check=True)


def main() -> None:
  rng = random.Random(SEED)
  qvalia = json.loads((HERE.parents[3] / "services/api/src/api/tests/invoicing/fixtures/qvalia-inbound-invoice.json").read_text("utf-8"))
  documents: list[list[Any]] = [[qvalia]] + [[document(rng)] for _ in range(2500)] + [[junk(rng)] for _ in range(40)]
  record("parity:invoicing_peppol_inbound_oracle.ts", "readAndExtract", documents, "peppol_inbound_extraction")
  record("src/lib/invoices/peppol-registration.ts", "preparePeppolParticipant", [[participant(rng)] for _ in range(1500)], "prepare_peppol_participant")


if __name__ == "__main__":
  main()
