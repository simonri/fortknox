"""The encoding cases of src/lib/import/__tests__/sie-parser.test.ts (ported early by import_export.api.05)."""

import pytest
from api.sie import service
from api.sie.sie_encoding import SieEncoding, decode_sie, detect_sie_encoding


@pytest.mark.parametrize(
  ("data", "encoding"),
  [
    ('#FLAGGA 0\n#FORMAT PC8\n#FNAMN "Företagskonto"\n'.encode(), "utf8"),
    (b"#FORMAT PC8\n#FNAMN F\xf6\xe4\xe5", "windows1252"),
    (b"#FLAGGA 0\n#FORMAT PC8\n#SIETYP 4\n", "utf8"),
    (b"#\x84\x86\x94\x84\x86", "cp437"),
    (b"#\xe4\xe5\xf6\xe4\xe5", "windows1252"),
    # The second bytes of Ä and Å are letters in CP437; they must not be counted as such.
    ("#ÄÅÖ".encode(), "utf8"),
    (b"#FNAMN F\xf6retag", "windows1252"),
    (b"\xef\xbb\xbf#\xe5", "utf8"),
    (b"#\x86\x86\x86", "cp437"),
    ("#åä".encode(), "utf8"),
    # Past the first 4 kB, where the detector once stopped.
    (b" " * 8000 + b"FORENING\xd6", "windows1252"),
  ],
)
def test_detects_the_encoding_from_the_bytes(data: bytes, encoding: SieEncoding) -> None:
  assert detect_sie_encoding(data) == encoding
  assert service.detect_sie_encoding(data) == encoding


@pytest.mark.parametrize(
  ("data", "encoding", "text"),
  [
    (b"\xe5\xe4\xf6", "windows1252", "åäö"),
    (b"\xc5\xc4\xd6", "windows1252", "ÅÄÖ"),
    (b"\x86\x84\x94", "cp437", "åäö"),
    ("Företag".encode(), "utf8", "Företag"),
    # TextDecoder takes the byte order mark off.
    ("\ufeff#FLAGGA 0".encode(), "utf8", "#FLAGGA 0"),
  ],
)
def test_decodes(data: bytes, encoding: SieEncoding, text: str) -> None:
  assert decode_sie(data, encoding) == text


def test_reads_the_file_again_when_the_encoding_was_wrong() -> None:
  assert decode_sie(b"F\xd6RENING", "utf8") == "FÖRENING"
  assert "\ufffd" not in decode_sie(b"f\x94r", "utf8")


def test_keeps_a_replacement_character_the_exporter_wrote() -> None:
  exported = '#VER A 1 20250501 "F\ufffdrs\ufffdljning"'
  assert service.decode_sie_file(exported.encode()) == exported
