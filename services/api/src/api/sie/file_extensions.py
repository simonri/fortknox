"""Accepted SIE file extensions (port of src/lib/import/sie-file-extensions.ts). SIE 4B gives export files `.SE` and
import files (SIE4I, from payroll or POS systems) `.SI`; several Swedish systems write `.sie`. One list on purpose: the
API, the web and the MCP upload tool each had their own and they drifted."""

import re
from typing import Final

SIE_FILE_EXTENSIONS: Final = (".se", ".sie", ".si")
SIE_FILE_EXTENSION_PATTERN_SOURCE: Final = rf"\.({'|'.join(extension[1:] for extension in SIE_FILE_EXTENSIONS)})$"
"""The JavaScript regex source, for a request schema."""
SIE_FILE_EXTENSIONS_SV: Final = ".se, .sie eller .si"
SIE_FILE_EXTENSIONS_EN: Final = ".se, .sie or .si"

_ANY_EXTENSION = re.compile(r"\.[a-z0-9]{1,5}\Z", re.IGNORECASE | re.ASCII)


def has_sie_file_extension(filename: str) -> bool:
  return filename.lower().endswith(SIE_FILE_EXTENSIONS)


def lacks_file_extension(filename: str) -> bool:
  """No extension at all, as when an export was saved without its `.se`: the upload surfaces then say to rename it."""
  return _ANY_EXTENSION.search(filename) is None
