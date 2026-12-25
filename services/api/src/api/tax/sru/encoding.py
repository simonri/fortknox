"""Encoding for Skatteverket SRU files. Port of src/lib/reports/sru-encoding.ts.

SRU submissions (INFO.SRU + BLANKETTER.SRU) must be ISO 8859-1 (Latin-1), never UTF-8: Swedish characters corrupt otherwise
and Skatteverket's filöverföringstjänst rejects the upload.
"""


def encode_iso_8859_1(value: str) -> bytes:
  """The Latin-1 bytes, '?' for a character outside the range: two of them for one outside the BMP, which is two UTF-16 units
  in Accounted."""
  return "".join("??" if char > "\uffff" else char for char in value).encode("latin-1", errors="replace")
