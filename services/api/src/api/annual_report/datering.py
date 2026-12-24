"""Datering of the årsredovisning (src/lib/bokslut/arsredovisning/datering.ts): the day its final content was determined
(taxonomy label of UndertecknandeArsredovisningDatum).

Each signer also dates their own signature (ÅRL 2 kap. 7 §), and the board determined the content no later than the
first of them signed it, so the datering is the EARLIEST signature date. Taking the latest one instead puts the
datering after a board signature whenever people sign on different days, which Bolagsverket flags as kontrollkod 1232
("Datum för årsredovisningen är senare än styrelsens underskrift").

One definition for the PDF and every iXBRL path (live draft, locked version, submission) so the filed document never
disagrees with the signed original.
"""

from collections.abc import Iterable

from api.annual_report.signature_pages import signature_date


def arsredovisning_datering(signed_at: Iterable[str | None]) -> str | None:
  """Takes signed_at instants or signature dates; None while nobody has signed."""
  return min((day for value in signed_at if (day := signature_date(value)) is not None), default=None)
