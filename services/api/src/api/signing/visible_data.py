"""What a BankID signature binds (port of src/lib/signing/visible-data.ts). userVisibleData is shown in the BankID app (simpleMarkdownV1)
and says what the signer signs; userNonVisibleData rides in the signature unseen and carries the document's SHA-256 and our ids, so the
signature is tied to exactly that file (eIDAS art. 26(d): any later change is detectable). TIC's own advice: the summary visible, the
document hash in the hidden part."""

import json
import re
from typing import Final, Literal, NotRequired, TypedDict

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.mailer.standard_webhook import node_base64_decode

_LINE_BREAKS: Final = js_re(r"[\r\n\t]+", "g")
_FORMATTING: Final = js_re(r"[*|#+]", "g")
_SPACES: Final = js_re(r"\s{2,}", "g")


class SignedPayload(TypedDict):
  v: Literal[1]
  # A wire value: it is inside every signature made here and in Accounted.
  kind: Literal["accounted.signing"]
  request: str
  signer: str
  # SHA-256 of the PDF the signer signs.
  sha256: str
  # For an årsredovisning: the locked version's content hash.
  content_hash: NotRequired[str]


def markdown_safe(value: str) -> str:
  """Text from people (titles, names, file names) inside simpleMarkdownV1: one line, without the characters that start formatting, and no
  trailing space (some BankID app versions fail on a space after bold)."""
  return js_trim(_SPACES.sub(" ", _FORMATTING.sub("", _LINE_BREAKS.sub(" ", value))))


def build_user_visible_data(
  *, title: str, company_name: str, file_name: str, sha256: str, signer_name: str, role_label: str | None = None, statement: str | None = None
) -> str:
  """`statement` replaces the default one, e.g. the board's årsredovisning wording."""
  role = f", {markdown_safe(role_label)}" if role_label else ""
  return "\n".join(
    [
      "# Signera dokument",
      "",
      markdown_safe(statement) if statement else f"Jag signerar *{markdown_safe(title)}* för {markdown_safe(company_name)}.",
      "",
      f"+ Undertecknare: {markdown_safe(signer_name)}{role}",
      f"+ Fil: {markdown_safe(file_name)}",
      f"+ Kontrollsumma (SHA-256): {sha256[:16]}",
    ]
  )


def build_user_non_visible_data(payload: SignedPayload) -> str:
  return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def signature_binds_payload(signature_xml_base64: str, user_non_visible_data: str) -> bool:
  """Whether a BankID signature (XML-DSig, base64 as TIC answers it) binds our userNonVisibleData. BankID carries it base64-encoded in
  usrNonVisibleData; the raw form is accepted too. Not a cryptographic verification of the signature (the XML and the OCSP response are
  stored for that); it refuses a signature of anything else."""
  carried = _signed_element(signature_xml_base64, "usrNonVisibleData")
  return carried is not None and user_non_visible_data in (carried, _decoded(carried))


def signed_visible_text(signature_xml_base64: str) -> str | None:
  """The text the BankID app showed, as the signature carries it (base64 in usrVisibleData): the record of what the signer approved, read
  from the signature itself rather than rebuilt. None when the XML has none."""
  carried = _signed_element(signature_xml_base64, "usrVisibleData")
  decoded = _decoded(carried) if carried is not None else ""
  return decoded if js_trim(decoded) else None


def _decoded(value: str) -> str:
  return node_base64_decode(value).decode("utf-8", "replace")


def _signed_element(signature_xml_base64: str, element: Literal["usrVisibleData", "usrNonVisibleData"]) -> str | None:
  pattern = rf"<(?:[A-Za-z0-9]+:)?{element}(?:\s[^>]*)?>([^<]*)</(?:[A-Za-z0-9]+:)?{element}>"
  match = re.search(pattern, _decoded(signature_xml_base64))
  return js_trim(match.group(1)) if match else None
