"""What the PDF's Underskrifter and Fastställelseintyg pages print, shared by the K2 and K3 documents
(src/lib/bokslut/arsredovisning/signature-pages.ts).

Three renders:
- 'signing': a version locked for signature (or signed, filed, registered). This is the copy the board prints and
  signs, so the blank lines stay: they are meant to be filled in by hand.
- 'draft': the live preview and every versionsutkast. Nobody signs a draft, so blank signature and date lines would
  only look like a form to fill in. They are left out and a short note says what goes there and when; anything already
  known (signer names, dates, the AGM) is printed.
- 'e_signing': the copy the board signs with BankID. It is archived once and frozen by its SHA-256, so it carries no
  date and no line to fill in: each signer's date is in their BankID signature, the datering is the earliest of them,
  and the signed copy's Signeringsbevis page prints both. The fastställelseintyg is signed at Bolagsverket after the
  årsstämma, never on this copy.

What the pages must contain (.claude/skills/swedish-financial-reporting):
- Underskrifter, ÅRL 2 kap. 7 §: every styrelseledamot and the VD sign; for räkenskapsår starting 2024-07-01 or later
  each signer states the date of their signature.
- Fastställelseintyg: the certificate that the income statement and the balance sheet were adopted at the årsstämma,
  with the date and the resolution on the result; it is filed with the årsredovisning (ÅRL 8 kap. 3 §).
"""

import re
from datetime import UTC, datetime, timedelta
from typing import Literal

from api.common.dates import today_iso_stockholm
from api.common.invariants.iso_date import ISO_DATE_RE
from api.common.pdf.number_text import js_date_parse_ms

type ArsredovisningPdfMode = Literal["draft", "signing", "e_signing"]

_SIGNING_STATUSES = frozenset({"ready_for_signature", "signed", "filed", "registered"})
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def pdf_mode_for_version_status(status: str | None) -> ArsredovisningPdfMode:
  """The render a stored version gets. The live preview (no version) and draft or superseded versions are drafts: none
  of them is the copy to sign."""
  return "signing" if status in _SIGNING_STATUSES else "draft"


def signature_date(signed_at: str | None) -> str | None:
  """The day a signature was given (YYYY-MM-DD), None while unsigned. signed_at is an instant: a signature recorded at
  00:30 in Stockholm is still the day before in UTC, so the Swedish calendar day is read from it, never the first ten
  characters of the UTC string. One definition for the PDF and every iXBRL path; a plain YYYY-MM-DD passes through
  unchanged."""
  if not signed_at:
    return None
  if re.fullmatch(ISO_DATE_RE, signed_at, re.ASCII):
    return signed_at
  instant = js_date_parse_ms(signed_at)
  return signed_at[:10] if instant is None else today_iso_stockholm(_EPOCH + timedelta(milliseconds=instant))


DRAFT_SIGNATURES_NOTE = (
  "Utkast. Årsredovisningen skrivs under av samtliga styrelseledamöter och eventuell VD, "
  + "och var och en anger datum för sin underskrift (ÅRL 2 kap. 7 §). "
  + "Raderna för underskrift och datum kommer med i den version som låses för underskrift."
)

DRAFT_NO_SIGNERS = "Inga undertecknare är registrerade ännu."

E_SIGNING_SIGNATURES_NOTE = (
  "Årsredovisningen undertecknas elektroniskt med BankID av samtliga styrelseledamöter och eventuell VD "
  + "(ÅRL 2 kap. 7 §). Datering och datum för varje underskrift framgår av de elektroniska underskrifterna "
  + "och av signeringsbeviset."
)


def e_signing_certificate_note(meeting: str) -> str:
  """`meeting`: "årsstämman" or, for an ekonomisk förening, "föreningsstämman"."""
  return f"Fastställelseintyget skrivs under elektroniskt hos Bolagsverket efter {meeting} och lämnas in tillsammans med årsredovisningen (ÅRL 8 kap. 3 §)."


# Who signs the fastställelseintyg: a styrelseledamot or the verkställande direktör (the intyg is filed under ÅRL 8 kap.
# 3 §). The same rule as CERTIFICATE_SIGNER_ROLES in workflow-schemas.ts.
CERTIFICATE_SIGNER = "styrelseledamot eller verkställande direktör"

# What a paper filing sends Bolagsverket is a bestyrkt kopia of the signed årsredovisning (ÅRL 8 kap. 3 § p. 1), so the
# one who signs the intyg on the copy also certifies it. Printed only on the version locked for signature.
PAPER_COPY_CERTIFICATION = "Jag intygar att denna kopia av årsredovisningen överensstämmer med originalet."
CERTIFICATE_SIGNER_LINE = "Styrelseledamot eller verkställande direktör (närvarande vid stämman)"


def draft_certificate_note(meeting: str) -> str:
  """`meeting`: "årsstämman" or, for an ekonomisk förening, "föreningsstämman"."""
  return (
    f"Utkast. Fastställelseintyget fylls i efter {meeting}: det intygar att resultaträkningen "
    + "och balansräkningen har fastställts, med datum för stämman och stämmans beslut om "
    + f"resultatdisposition, skrivs under av en {CERTIFICATE_SIGNER} och lämnas till "
    + "Bolagsverket tillsammans med årsredovisningen (ÅRL 8 kap. 3 §)."
  )
