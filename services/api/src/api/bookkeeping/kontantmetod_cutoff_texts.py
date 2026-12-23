"""Texts of the kontantmetoden year-end cut-off (#3440) that the web app renders too (port of
src/lib/core/bookkeeping/kontantmetod-cutoff-texts.ts, bookkeeping.api.17; ported early by bookkeeping.delta.27)."""

from collections.abc import Iterable


def legacy_kontantmetod_vandning_warning(period_ends: Iterable[str]) -> str | None:
  """legacyKontantmetodVandningWarning: the warning for a company with a year end closed by a legacy cut-off (aggregate
  verifikat with a vändning on day one, self-hosted only; code LEGACY_KONTANTMETOD_VANDNING), from each legacy cut-off's
  period_end. Its posted figures stand and the VAT functions still exclude its vändning, so nothing filed moves; but an
  invoice it covered that was paid the year after booked revenue and moms again at payment. None when there is none."""
  ends = sorted(set(period_ends))
  if not ends:
    return None
  return (
    f"Räkenskapsår som slutade {', '.join(ends)} stängdes med en äldre kontantmetodavgränsning med vändning. "
    + "Makulera inte vändningarna: de bokförda och redovisade beloppen ska stå kvar. "
    + "En faktura som den avgränsningen omfattade och som betalades året efter kan ha fått momsen redovisad "
    + "både vid bokslutet och vid betalningen. Låt redovisningsbyrån bedöma om en rättad momsdeklaration behövs."
  )
