"""Tripwire for SIE text already decoded wrongly upstream (port of src/lib/import/sie-artifact-scan.ts).

Our own decoding is right, but some doors receive a string, and a file can have been re-saved after a bad decode: CP437
bytes read as Windows-1252 leave a C1 special where a Swedish letter stood. The scan warns and never blocks. Two flagged
texts are needed, so one legitimate curly quote in a description does not raise it."""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Final

from api.bookkeeping.charset_repair import has_cp1252_artifact

SIE_ARTIFACT_THRESHOLD: Final = 2
_MAX_SAMPLES: Final = 3


@dataclass(frozen=True, slots=True)
class SieArtifactScan:
  artifact_count: int
  samples: list[str]
  """Up to three distinct flagged texts, in the order met."""

  @property
  def flagged(self) -> bool:
    return self.artifact_count >= SIE_ARTIFACT_THRESHOLD


def _texts(parsed: Mapping[str, Any]) -> Iterator[str | None]:
  """Account names, then each voucher's text and its lines'."""
  for account in parsed["accounts"]:
    yield account.get("name")
  for voucher in parsed["vouchers"]:
    yield voucher.get("description")
    for line in voucher["lines"]:
      yield line.get("description")


def scan_sie_for_cp1252_artifacts(parsed: Mapping[str, Any]) -> SieArtifactScan:
  hits = [text for text in _texts(parsed) if text and has_cp1252_artifact(text)]
  return SieArtifactScan(artifact_count=len(hits), samples=list(dict.fromkeys(hits))[:_MAX_SAMPLES])


def format_sie_artifact_warning(scan: SieArtifactScan) -> str:
  """The Swedish warning (SIE warnings are a Swedish-only surface). The characters it quotes are the signature itself."""
  example = f' (till exempel "{scan.samples[0]}")' if scan.samples else ""
  return (
    f"Filens text verkar vara felaktigt teckenkodad: {scan.artifact_count} textfält innehåller "
    + f"tecken som ”, „ eller Ž i stället för å, ä eller ö{example}. "
    + "Importen blockeras inte, men granska kontonamn och verifikationstexter."
  )
