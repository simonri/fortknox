"""KU20 (Kontrolluppgift om ränteinkomst) for interest the company paid on a loan from a natural person (port of
src/lib/bolaget/owner-tax/ku20-xml.ts): the same Kontrolluppgifter file as KU31 (schema 12.0, inkomstår 2026; the envelope and the
recipients' checks from capital/ku31_xml.py), one blankett 2323 per recipient.

From Skatteverket's schema and field list (Kontrolluppgifter_COMPONENT_12.0.xsd, KU20TYPE; "Field names and synchronisation checks 2026"):

  KU20: AvdragenSkatt 001 (tax withheld), Delagare 061 (the recipient is a delägare in a fåmansföretag or a närstående), Inkomstar 203,
  RanteinkomstEjKonto 503 (interest not from a bank account: an owner loan), Specifikationsnummer 570, InkomsttagareKU20 (215, 216/217,
  and 218-220 for a samordningsnummer), UppgiftslamnareKU20 (201, 202).

Amounts are whole kronor with the öre dropped (SFF 2011:1261 22:1). Control 070 (FK500 must exist without 205, 001, 503 and 504) holds
because 503 is always written; control 071 (502 never with 503) because 502 is never written. Pure: no I/O."""

from collections.abc import Sequence
from typing import Final

from api.corporate.capital.ku31_xml import (
  KU31_INCOME_YEAR,
  Ku31Issue,
  KuFieldIssue,
  KuFileCommon,
  KuRecipient,
  el,
  ku_blankett,
  ku_file_opening,
  ku_payer_lines,
  ku_recipient_lines,
  validate_ku_common,
  validate_ku_recipients,
  whole_between,
)
from api.money import Number, to_double

KU20_BLANKETT_NUMBER: Final = "2323"
# The inkomstår schema 12.0 is for (the same file as KU31).
KU20_INCOME_YEAR: Final = KU31_INCOME_YEAR


class Ku20Recipient(KuRecipient):
  # Field 503, whole kronor.
  interest: Number
  # Field 001, whole kronor (0 is not written).
  tax_withheld: Number
  # Field 061.
  delagare: bool


class Ku20FileInput(KuFileCommon):
  recipients: Sequence[Ku20Recipient]


def _amount_issues(r: Ku20Recipient) -> list[KuFieldIssue]:
  issues: list[KuFieldIssue] = []
  if not whole_between(r["interest"], 0, 9_999_999_999):
    issues.append(("KU20_INTEREST", "503", "Räntebeloppet är ogiltigt."))
  if not whole_between(r["tax_withheld"], 0, to_double(r["interest"])):
    issues.append(("KU20_TAX", "001", "Den avdragna skatten är ogiltig."))
  return issues


def validate_ku20_file(input_: Ku20FileInput) -> list[Ku31Issue]:
  issues = validate_ku_common(input_, "KU20")
  if not input_["recipients"]:
    message = "Det finns ingen ränta till fysiska personer att lämna kontrolluppgift för."
    issues.append({"code": "KU20_NO_RECIPIENTS", "field": "Blankett", "message_sv": message})
  return [*issues, *validate_ku_recipients("KU20", input_["payer_org_number"], input_["recipients"], _amount_issues)]


class Ku20ValidationError(Exception):
  def __init__(self, issues: list[Ku31Issue]) -> None:
    self.issues = issues
    super().__init__(f"KU20 file invalid: {', '.join(i['code'] for i in issues)}")


def build_ku20_xml(input_: Ku20FileInput) -> str:
  """The KU20 XML file. Raises Ku20ValidationError when validate_ku20_file finds anything."""
  issues = validate_ku20_file(input_)
  if issues:
    raise Ku20ValidationError(issues)
  out = ku_file_opening(input_)
  for r in sorted(input_["recipients"], key=lambda r: to_double(r["specification_number"])):
    content = [
      *([el("AvdragenSkatt", r["tax_withheld"], "001")] if r["tax_withheld"] > 0 else []),
      *([el("Delagare", 1, "061")] if r["delagare"] else []),
      el("Inkomstar", input_["income_year"], "203"),
      el("RanteinkomstEjKonto", r["interest"], "503"),
      el("Specifikationsnummer", r["specification_number"], "570"),
      "<ku:InkomsttagareKU20>",
      *(f"  {line}" for line in ku_recipient_lines(r)),
      "</ku:InkomsttagareKU20>",
      *ku_payer_lines("KU20", input_),
    ]
    out += ku_blankett("KU20", KU20_BLANKETT_NUMBER, input_, content)
  return "\n".join([*out, "</Skatteverket>", ""])
