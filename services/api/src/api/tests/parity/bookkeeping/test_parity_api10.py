"""bookkeeping.api.10 against Accounted, recorded by docs/port/tools/parity/record_bookkeeping_api10.py:
api.bookkeeping.kontantmetod_cutoff's build_cutoff_note. The fingerprint is in test_parity_delta27.py."""

from api.bookkeeping.kontantmetod_cutoff import build_cutoff_note


def test_build_cutoff_note_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(build_cutoff_note, parity_fixture("bookkeeping/api10_build_cutoff_note.expected.json.gz"))
