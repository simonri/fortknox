"""src/lib/bokslut/arsredovisning/__tests__/datering.test.ts."""

from api.annual_report.datering import arsredovisning_datering


class TestArsredovisningDatering:
  def test_is_the_earliest_signature_date_so_it_never_falls_after_a_board_signature(self) -> None:
    assert arsredovisning_datering(["2026-02-21T10:00:00Z", "2026-02-20T10:00:00Z", "2026-03-02T10:00:00Z"]) == "2026-02-20"

  def test_reads_signing_instants_as_swedish_days(self) -> None:
    assert arsredovisning_datering(["2026-10-22T22:02:16Z", "2026-10-23T10:00:00Z"]) == "2026-10-23"

  def test_skips_signers_who_have_not_signed_yet(self) -> None:
    assert arsredovisning_datering([None, "2026-02-21", None]) == "2026-02-21"

  def test_is_none_while_nobody_has_signed(self) -> None:
    assert arsredovisning_datering([]) is None
    assert arsredovisning_datering([None, None]) is None
