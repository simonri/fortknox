"""Port of the rest of src/lib/transactions/__tests__/external-id.test.ts (55 of its 65 cases; the amountToOre and
buildStableExternalIds cases are test_external_id_stable_ids.py, banking.api.05).

TestShiftIsoDate is the previous pin's: shiftIsoDate is gone upstream, and goes here with ingest.py (banking.delta.18).
"""

from typing import Any

import pytest
from api.transactions.external_id import (
  BANK_REDATE_MAX_DAYS,
  BOOKING_DATE_ID_SOURCES,
  FALLBACK_DESCRIPTION,
  PROVIDER_BOOKING_ID_SOURCES,
  bank_feed_iban_of,
  build_stable_external_ids,
  content_bucket_key,
  descriptions_bridge,
  drop_repeated_bank_rows,
  ids_prove_distinct_bookings,
  normalize_imported_description,
  reconcile_stable_external_ids,
  shift_iso_date,
)


class TestContentBucketKey:
  def test_keys_off_date_ore_only_no_description(self) -> None:
    assert content_bucket_key("2024-06-15", -250) == "2024-06-15|-25000"

  def test_matches_a_js_number_against_a_postgrest_numeric_string_for_the_same_amount(self) -> None:
    assert content_bucket_key("2024-06-15", -250) == content_bucket_key("2024-06-15", "-250.00")

  def test_separates_distinct_amounts_and_dates_into_distinct_buckets(self) -> None:
    assert content_bucket_key("2024-06-15", -250) != content_bucket_key("2024-06-15", -100)
    assert content_bucket_key("2024-06-15", -250) != content_bucket_key("2024-06-16", -250)


class TestDescriptionsBridge:
  def test_bridges_prefix_preserving_psd2_enrichment(self) -> None:
    assert descriptions_bridge("KAFFE", "KAFFE  BG 0000000000 Bg-bet. via internet") is True
    assert descriptions_bridge("UTBETALNING Insättning", "UTBETALNING") is True
    assert descriptions_bridge("REF 000000 Europabetalning", "REF 000000") is True

  def test_is_case_and_whitespace_insensitive(self) -> None:
    assert descriptions_bridge("  Mataffär Solna  ", "mataffär solna") is True

  def test_bridges_whitespace_only_rendering_drift_including_a_dropped_space(self) -> None:
    assert descriptions_bridge("2025DEC58 BRANDHEROES\r\nURSPRUNGLIGT BELOPP M M: EUR", "2025DEC58 BRANDHEROES URSPRUNGLIGT BELOPP M M: EUR") is True
    assert descriptions_bridge("005 BaBylissURSPRUNGLIGT BELOPP M M: SEK", "005 BaByliss URSPRUNGLIGT BELOPP M M: SEK") is True
    assert (
      descriptions_bridge(
        "BRANDHEROES APSFAK 008URSPRUNGLIGT BELOPP M M: EUR",
        "BRANDHEROES APSFAK 008 URSPRUNGLIGT BELOPP M M: EUR                 2162943703022614",
      )
      is True
    )

  def test_whitespace_stripping_does_not_bridge_genuinely_distinct_references(self) -> None:
    assert descriptions_bridge("REF-AAAA 1111", "REF-BBBB 2222") is False
    assert descriptions_bridge(" \r\n ", "anything") is False
    assert descriptions_bridge(" \r\n ", "  ") is True

  def test_does_not_bridge_genuinely_distinct_descriptions_sharing_a_date_amount(self) -> None:
    assert descriptions_bridge("REF-AAAA1111", "REF-BBBB2222") is False
    assert descriptions_bridge("PMT.Ref AAA", "PMT.Ref BBB") is False
    assert descriptions_bridge("Coffee", "Lunch") is False

  def test_does_not_let_a_blank_description_wildcard_match_a_described_row(self) -> None:
    assert descriptions_bridge("", "anything") is False
    assert descriptions_bridge("anything", None) is False
    assert descriptions_bridge(None, "") is True


class TestNormalizeImportedDescription:
  def test_maps_empty_whitespace_only_titles_to_the_swedish_neutral(self) -> None:
    assert normalize_imported_description("") == FALLBACK_DESCRIPTION
    assert normalize_imported_description("   ") == FALLBACK_DESCRIPTION
    assert normalize_imported_description(None) == FALLBACK_DESCRIPTION

  def test_maps_the_legacy_english_unknown_sentinel_to_the_swedish_neutral(self) -> None:
    assert normalize_imported_description("Unknown") == FALLBACK_DESCRIPTION
    assert normalize_imported_description("unknown") == FALLBACK_DESCRIPTION
    assert normalize_imported_description("  UNKNOWN  ") == FALLBACK_DESCRIPTION

  def test_preserves_a_real_title_and_trims_surrounding_whitespace(self) -> None:
    assert normalize_imported_description("ICA Maxi Solna") == "ICA Maxi Solna"
    assert normalize_imported_description("  Lön juni  ") == "Lön juni"

  def test_does_not_clobber_a_real_title_that_merely_contains_the_word_unknown(self) -> None:
    assert normalize_imported_description("Unknown Pizza AB") == "Unknown Pizza AB"


class TestShiftIsoDate:
  def test_shifts_a_date_forward_and_backward_by_whole_days(self) -> None:
    assert shift_iso_date("2024-06-15", 1) == "2024-06-16"
    assert shift_iso_date("2024-06-15", -1) == "2024-06-14"
    assert shift_iso_date("2024-06-15", 0) == "2024-06-15"

  def test_crosses_month_and_year_boundaries(self) -> None:
    assert shift_iso_date("2024-06-30", 1) == "2024-07-01"
    assert shift_iso_date("2024-07-01", -1) == "2024-06-30"
    assert shift_iso_date("2025-12-31", 1) == "2026-01-01"
    assert shift_iso_date("2026-01-01", -1) == "2025-12-31"

  def test_handles_the_leap_day_deterministically(self) -> None:
    assert shift_iso_date("2024-02-28", 1) == "2024-02-29"
    assert shift_iso_date("2024-03-01", -1) == "2024-02-29"
    assert shift_iso_date("2025-02-28", 1) == "2025-03-01"


def _id(n: int) -> str:
  return f"eb_SE47_2026-09-21_20000_{n}"


STORED = [{"externalId": _id(0), "desc": "12305999102631"}, {"externalId": _id(1), "desc": "12305999102621"}]


class TestReconcileStableExternalIds:
  def test_gives_a_late_booked_sibling_a_fresh_index_instead_of_a_stored_rows_id(self) -> None:
    ids = reconcile_stable_external_ids(
      [
        {"external_id": _id(0), "description": "12305999102631"},
        {"external_id": _id(1), "description": "12305999102641"},
        {"external_id": _id(2), "description": "12305999102621"},
      ],
      STORED,
    )
    assert ids == [_id(0), _id(2), _id(1)]

  def test_maps_an_unchanged_set_back_onto_the_stored_ids_whatever_the_order(self) -> None:
    ids = reconcile_stable_external_ids(
      [{"external_id": _id(0), "description": "12305999102621"}, {"external_id": _id(1), "description": "12305999102631"}],
      STORED,
    )
    assert ids == [_id(1), _id(0)]

  def test_keeps_the_id_of_a_row_whose_description_drifted_without_bridging(self) -> None:
    ids = reconcile_stable_external_ids([{"external_id": _id(0), "description": "Insättning"}], [{"externalId": _id(0), "desc": "12305999102631"}])
    assert ids == [_id(0)]

  def test_gives_a_late_identical_description_twin_the_next_free_index(self) -> None:
    ids = reconcile_stable_external_ids(
      [{"external_id": _id(0), "description": "Swish"}, {"external_id": _id(1), "description": "Swish"}], [{"externalId": _id(0), "desc": "swish"}]
    )
    assert ids == [_id(0), _id(1)]

  def test_never_pairs_a_stored_row_the_feed_reads_as_not_booked_which_still_holds_its_index(self) -> None:
    # banking.delta.08 (crm#2076): even a bridging description on the same id takes a fresh index.
    stored = [{"externalId": _id(0), "desc": "reservation kortköp", "notBooked": True}]
    assert reconcile_stable_external_ids([{"external_id": _id(0), "description": "Reservation Kortköp"}], stored) == [_id(1)]

  def test_leaves_non_stable_ids_and_families_without_stored_rows_untouched(self) -> None:
    ids = reconcile_stable_external_ids(
      [
        {"external_id": "csv_lunar_ab12cd34", "description": "12305999102621"},
        {"external_id": "eb_SE47_2026-09-22_20000_0", "description": "12305999102621"},
      ],
      [*STORED, {"externalId": "csv_lunar_ab12cd34", "desc": "other"}],
    )
    assert ids == ["csv_lunar_ab12cd34", "eb_SE47_2026-09-22_20000_0"]


SCOPE = "eb_SE0000000000000000000001"


def feed_id(day: str, ore: int, n: int) -> str:
  return f"{SCOPE}_{day}_{ore}_{n}"


def _ref(ptid: str | None, over: dict[str, Any]) -> dict[str, Any]:
  return {"source": "open_payments", "bankConnectionId": "bc-1", "providerTransactionId": ptid, **over}


def incoming_row(day: str, ore: int, n: int, ptid: str | None, description: str = "Fee", **over: Any) -> dict[str, Any]:
  return {"external_id": feed_id(day, ore, n), "description": description, **_ref(ptid, over)}


def stored_row(day: str, ore: int, n: int, ptid: str | None, desc: str = "fee", **over: Any) -> dict[str, Any]:
  return {"externalId": feed_id(day, ore, n), "desc": desc, **_ref(ptid, over)}


class TestReconcileByTheBanksOwnId:
  """crm#2024. The observed shape: three fees and a payment stored on the 15th; a later read dates one fee and the
  payment on the 16th under the same bank ids, next to a new fee of the 16th."""

  STORED_DAY_15 = [
    stored_row("2026-11-15", -99, 0, "fee-1"),
    stored_row("2026-11-15", -125000, 0, "pay-1", "överföring"),
    stored_row("2026-11-15", -99, 1, "fee-2"),
    stored_row("2026-11-15", -99, 2, "fee-3"),
  ]
  REREAD = [
    incoming_row("2026-11-16", -99, 0, "fee-4"),
    incoming_row("2026-11-16", -99, 1, "fee-1"),
    incoming_row("2026-11-16", -125000, 0, "pay-1", "Överföring"),
    incoming_row("2026-11-15", -99, 0, "fee-2"),
    incoming_row("2026-11-15", -99, 1, "fee-3"),
  ]

  def test_pairs_an_entry_the_bank_re_dated_by_a_day_with_its_stored_row_and_each_same_day_fee_with_its_own(self) -> None:
    assert reconcile_stable_external_ids(self.REREAD, self.STORED_DAY_15) == [
      feed_id("2026-11-16", -99, 0),  # new
      feed_id("2026-11-15", -99, 0),  # fee-1, stored on the 15th
      feed_id("2026-11-15", -125000, 0),  # pay-1, stored on the 15th
      feed_id("2026-11-15", -99, 1),  # fee-2
      feed_id("2026-11-15", -99, 2),  # fee-3
    ]

  def test_without_bank_ids_keeps_the_occurrence_pairing_it_had(self) -> None:
    bare = [{**row, "providerTransactionId": None} for row in self.REREAD]
    assert reconcile_stable_external_ids(bare, self.STORED_DAY_15) == [
      feed_id("2026-11-16", -99, 0),
      feed_id("2026-11-16", -99, 1),
      feed_id("2026-11-16", -125000, 0),
      feed_id("2026-11-15", -99, 0),
      feed_id("2026-11-15", -99, 1),
    ]

  def test_pairs_same_day_rows_by_bank_id_before_the_occurrence_index(self) -> None:
    ids = reconcile_stable_external_ids(
      [incoming_row("2026-11-15", -99, 0, "fee-2"), incoming_row("2026-11-15", -99, 1, "fee-1")],
      [stored_row("2026-11-15", -99, 0, "fee-1"), stored_row("2026-11-15", -99, 1, "fee-2")],
    )
    assert ids == [feed_id("2026-11-15", -99, 1), feed_id("2026-11-15", -99, 0)]

  def test_never_takes_a_stored_row_across_days_while_a_row_of_its_own_day_could_still_be_it(self) -> None:
    # A bank that hands its ids out by position: the stored fee comes back on its own day under a new id, and a new
    # fee of the 16th takes the old id.
    ids = reconcile_stable_external_ids(
      [incoming_row("2026-11-16", -99, 0, "id-1"), incoming_row("2026-11-15", -99, 0, "id-2")], [stored_row("2026-11-15", -99, 0, "id-1")]
    )
    assert ids == [feed_id("2026-11-16", -99, 0), feed_id("2026-11-15", -99, 0)]

  def test_leaves_the_row_new_when_the_read_does_not_cover_the_stored_rows_day(self) -> None:
    ids = reconcile_stable_external_ids([incoming_row("2026-11-16", -99, 0, "fee-1")], [stored_row("2026-11-15", -99, 0, "fee-1")])
    assert ids == [feed_id("2026-11-16", -99, 0)]

  def test_leaves_the_row_new_past_the_redate_limit_when_the_text_changed_or_under_another_amount(self) -> None:
    covering = incoming_row("2026-11-15", -1, 0, "other")
    stored = [stored_row("2026-11-15", -99, 0, "fee-1")]
    far = f"2026-11-{15 + BANK_REDATE_MAX_DAYS + 1}"
    for row in (incoming_row(far, -99, 0, "fee-1"), incoming_row("2026-11-16", -99, 0, "fee-1", "Ränta"), incoming_row("2026-11-16", -98, 0, "fee-1")):
      assert reconcile_stable_external_ids([covering, row], stored) == [covering["external_id"], row["external_id"]]

  def test_trusts_no_bank_id_the_read_repeats_or_two_stored_rows_share(self) -> None:
    covering = incoming_row("2026-11-15", -1, 0, "other")
    ids = reconcile_stable_external_ids(
      [covering, incoming_row("2026-11-16", -99, 0, "fee-1"), incoming_row("2026-11-16", -99, 1, "fee-1")], [stored_row("2026-11-15", -99, 0, "fee-1")]
    )
    assert ids == [covering["external_id"], feed_id("2026-11-16", -99, 0), feed_id("2026-11-16", -99, 1)]
    ids = reconcile_stable_external_ids(
      [covering, incoming_row("2026-11-16", -99, 0, "fee-1")], [stored_row("2026-11-15", -99, 0, "fee-1"), stored_row("2026-11-14", -99, 0, "fee-1")]
    )
    assert ids == [covering["external_id"], feed_id("2026-11-16", -99, 0)]

  def test_pairs_only_within_one_feed_one_connection_and_one_account_scope(self) -> None:
    covering = incoming_row("2026-11-15", -1, 0, "other")
    stored = [stored_row("2026-11-15", -99, 0, "fee-1")]
    for over in ({"bankConnectionId": "bc-2"}, {"source": "enable_banking"}, {"source": "csv_lunar"}):
      ids = reconcile_stable_external_ids([covering, incoming_row("2026-11-16", -99, 0, "fee-1", "Fee", **over)], stored)
      assert ids == [covering["external_id"], feed_id("2026-11-16", -99, 0)]
    other = {**incoming_row("2026-11-16", -99, 0, "fee-1"), "external_id": "eb_SE99_2026-11-16_-99_0"}
    assert reconcile_stable_external_ids([covering, other], stored) == [covering["external_id"], "eb_SE99_2026-11-16_-99_0"]

  def test_keeps_one_row_per_entry_when_the_stored_day_also_gets_a_new_look_alike(self) -> None:
    # fee-1 moved to the 16th and a fee with a bank id never seen lands on the 15th: from the ids alone it could be
    # fee-1 under a new id. The move is refused: two rows for two entries, and nothing swallowed.
    ids = reconcile_stable_external_ids(
      [incoming_row("2026-11-15", -99, 0, "fee-9"), incoming_row("2026-11-16", -99, 0, "fee-1")], [stored_row("2026-11-15", -99, 0, "fee-1")]
    )
    assert ids == [feed_id("2026-11-15", -99, 0), feed_id("2026-11-16", -99, 0)]


class TestReconcileAStoredRowTheFeedReadsAsNotBooked:
  """crm#2076. A Nordea card hold stored before the sync left holds out of its read: the hold keeps index 0, and the
  purchase booked on its day for its amount is now the only row of the read with that day and amount, so it comes as _0."""

  REF = {"source": "enable_banking", "bankConnectionId": "bc-1"}
  HOLD = {
    "externalId": "eb_SE0000000000000000000002_2026-11-20_-12900_0",
    "desc": "reservation kortköp bokhandeln",
    "providerTransactionId": "hold-1",
    "notBooked": True,
    **REF,
  }

  @staticmethod
  def hold_id(n: int) -> str:
    return f"eb_SE0000000000000000000002_2026-11-20_-12900_{n}"

  def purchase(self, ptid: str | None, description: str = "Kortköp 261119 BOKHANDELN") -> dict[str, Any]:
    return {"external_id": self.hold_id(0), "description": description, "providerTransactionId": ptid, **self.REF}

  def test_gives_the_purchase_a_fresh_index_instead_of_the_holds_id(self) -> None:
    assert reconcile_stable_external_ids([self.purchase("pay-1")], [self.HOLD]) == [self.hold_id(1)]

  def test_pairs_it_by_nothing_else_either_not_the_banks_id_not_a_bridging_text(self) -> None:
    assert reconcile_stable_external_ids([self.purchase("hold-1")], [self.HOLD]) == [self.hold_id(1)]
    assert reconcile_stable_external_ids([self.purchase("pay-1", "Reservation Kortköp")], [self.HOLD]) == [self.hold_id(1)]

  def test_leaves_the_rows_around_it_paired_as_before(self) -> None:
    # The purchase an earlier sync stored next to the hold, at index 1.
    stored = [self.HOLD, {"externalId": self.hold_id(1), "desc": "kortköp 261119 bokhandeln", "providerTransactionId": "pay-1", **self.REF}]
    assert reconcile_stable_external_ids([self.purchase("pay-1")], stored) == [self.hold_id(1)]
    assert reconcile_stable_external_ids([self.purchase(None)], stored) == [self.hold_id(1)]

  def test_unmarked_the_stored_row_takes_the_purchase_by_its_id_alone_as_for_any_row(self) -> None:
    plain = {k: v for k, v in self.HOLD.items() if k != "notBooked"}
    assert reconcile_stable_external_ids([self.purchase("pay-1")], [plain]) == [self.hold_id(0)]


def swish(ptid: str | None, description: str | None = None, amount: Any = 250, day: str = "2026-06-15") -> dict[str, Any]:
  return {"ptid": ptid, "date": day, "amount": amount, "description": f"Swish {ptid}" if description is None else description}


def drop(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return drop_repeated_bank_rows(
    rows, lambda r: {"providerTransactionId": r["ptid"], "date": r["date"], "amount": r["amount"], "description": r["description"]}
  )


class TestDropRepeatedBankRows:
  """crm#1295."""

  def test_drops_a_bank_entry_the_response_served_twice_keeping_the_first_copy_in_place(self) -> None:
    rows = [swish("P1"), swish("P2"), swish("P1"), swish("P3"), swish("P2")]
    assert drop(rows) == [rows[0], rows[1], rows[3]]

  def test_keeps_two_equal_payments_on_the_same_day_different_bank_ids_are_different_entries(self) -> None:
    rows = [swish("P1", "Swish"), swish("P2", "Swish")]
    assert drop(rows) == rows

  def test_never_drops_rows_without_a_bank_id_however_alike(self) -> None:
    rows = [swish(None, "Kaffe"), swish(None, "Kaffe"), swish("", "Kaffe"), swish("  ", "Kaffe")]
    assert drop(rows) == rows

  def test_keeps_rows_that_share_a_bank_id_but_differ_in_date_amount_or_description(self) -> None:
    shared = "2026-06-15.0"
    rows = [swish(shared, "ICA"), swish(shared, "ICA", day="2026-06-16"), swish(shared, "ICA", 500), swish(shared, "Coop")]
    assert drop(rows) == rows

  def test_compares_amounts_in_ore_so_a_numeric_string_and_a_number_are_the_same_amount(self) -> None:
    assert len(drop([swish("P1", "Swish", 250), swish("P1", "Swish", "250.00")])) == 1


class TestARepeatingFetchFollowedByACompleteOne:
  """The crm#1295 sequence on a small scale. Fetch 1 pages unstably: it serves 4 and 3 twice and leaves out 7 and 6.
  Fetch 2 is complete, and is re-keyed against the stored rows of the first the way ingest does."""

  FETCH_1 = [swish(f"P{n}", f"Swish ref-{n}") for n in (8, 5, 4, 3, 4, 3, 2, 1)]
  FETCH_2 = [swish(f"P{n}", f"Swish ref-{n}") for n in (8, 7, 6, 5, 4, 3, 2, 1)]

  def second_sync(self, drop_repeats: bool) -> tuple[list[dict[str, Any]], list[str]]:
    first = drop(self.FETCH_1) if drop_repeats else self.FETCH_1
    second = drop(self.FETCH_2) if drop_repeats else self.FETCH_2
    stored = [{"externalId": i, "desc": r["description"]} for i, r in zip(build_stable_external_ids("eb", "SE00", first), first, strict=True)]
    incoming = [{"external_id": i, "description": r["description"]} for i, r in zip(build_stable_external_ids("eb", "SE00", second), second, strict=True)]
    return stored, reconcile_stable_external_ids(incoming, stored)

  def test_stores_each_entry_once_and_imports_both_rows_the_first_fetch_left_out(self) -> None:
    stored, ids = self.second_sync(True)
    assert len(stored) == 6
    stored_id = {s["desc"]: s["externalId"] for s in stored}
    # 7 and 6 (positions 1 and 2) are new: ids no stored row holds.
    assert not {ids[1], ids[2]} & set(stored_id.values())
    assert ids[1] != ids[2]
    # Every other row is re-keyed onto its own stored row: a Layer-1 duplicate.
    for position, n in ((0, 8), (3, 5), (4, 4), (5, 3), (6, 2), (7, 1)):
      assert ids[position] == stored_id[f"Swish ref-{n}"]

  def test_without_the_drop_a_stored_copy_swallows_a_row_the_first_fetch_left_out(self) -> None:
    stored, ids = self.second_sync(False)
    assert len(stored) == 8
    # Row 6 takes the id of the second copy of 4 and Layer 1 would skip it.
    assert ids[2] in {s["externalId"] for s in stored}


def stripe(external_id: str | None, **over: Any) -> dict[str, Any]:
  return {"external_id": external_id, "import_source": "stripe", "bank_connection_id": None, **over}


class TestIdsProveDistinctBookings:
  """crm#1271."""

  def test_lists_only_feeds_whose_stored_ids_are_the_providers_own_per_booking_references(self) -> None:
    assert set(PROVIDER_BOOKING_ID_SOURCES) == {"stripe"}

  def test_proves_two_stripe_rows_with_different_balance_transaction_ids_distinct(self) -> None:
    assert ids_prove_distinct_bookings(stripe("stripe_acct_A_txn_1_fee"), stripe("stripe_acct_A_txn_2_fee")) is True

  def test_does_not_prove_anything_for_the_same_id(self) -> None:
    assert ids_prove_distinct_bookings(stripe("stripe_acct_A_txn_1"), stripe("stripe_acct_A_txn_1")) is False

  def test_does_not_prove_anything_when_either_id_is_missing(self) -> None:
    assert ids_prove_distinct_bookings(stripe(None), stripe("stripe_acct_A_txn_1")) is False
    assert ids_prove_distinct_bookings(stripe("stripe_acct_A_txn_1"), stripe(None)) is False
    assert ids_prove_distinct_bookings({}, stripe("stripe_acct_A_txn_1")) is False

  def test_does_not_prove_anything_across_two_channels(self) -> None:
    assert ids_prove_distinct_bookings(stripe("stripe_acct_A_txn_1"), stripe("x", import_source="mcp")) is False
    assert ids_prove_distinct_bookings(stripe("stripe_acct_A_txn_1"), stripe("y", import_source="csv_generic_csv")) is False

  def test_does_not_prove_anything_across_two_bank_connections_of_the_same_feed(self) -> None:
    a, b = stripe("stripe_acct_A_txn_1", bank_connection_id="bc-1"), stripe("stripe_acct_A_txn_2", bank_connection_id="bc-2")
    assert ids_prove_distinct_bookings(a, b) is False

  @pytest.mark.parametrize(
    ("ids", "source", "connection"),
    [
      (("eb_SE00_2026-10-01_-443_0", "eb_SE00_2026-10-01_-443_1"), "enable_banking", "bc-1"),
      (("eb_SE00_2026-10-01_-443_0", "eb_SE00_2026-10-01_-443_1"), "open_payments", None),
      (("generic_csv_aaaa", "generic_csv_bbbb"), "csv_generic_csv", None),
    ],
  )
  def test_never_trusts_derived_ids_bank_feeds_and_file_imports_dedup_on_content(self, ids: tuple[str, str], source: str, connection: str | None) -> None:
    a, b = ({"external_id": i, "import_source": source, "bank_connection_id": connection} for i in ids)
    assert ids_prove_distinct_bookings(a, b) is False


def feed(external_id: str | None, ptid: str | None = None, **over: Any) -> dict[str, Any]:
  return {"external_id": external_id, "import_source": "enable_banking", "bank_connection_id": "bc-1", "provider_transaction_id": ptid, **over}


class TestIdsProveDistinctBookingsForBankFeedsAndBankFiles:
  """crm#1312."""

  def test_lists_the_feeds_whose_ids_carry_the_booking_date(self) -> None:
    assert sorted(BOOKING_DATE_ID_SOURCES) == ["enable_banking", "open_payments"]

  def test_proves_two_rows_of_one_feed_booked_on_different_days_distinct(self) -> None:
    assert ids_prove_distinct_bookings(feed("eb_SE00_2026-10-15_39500_3"), feed("eb_SE00_2026-10-14_39500_3")) is True
    a = feed("eb_SE00_2026-10-15_39500_0", import_source="open_payments")
    assert ids_prove_distinct_bookings(a, feed("eb_SE00_2026-10-16_39500_0", import_source="open_payments")) is True

  def test_proves_two_same_day_rows_of_one_amount_distinct_when_both_carry_a_bank_id_and_the_ids_differ(self) -> None:
    assert ids_prove_distinct_bookings(feed("eb_SE00_2026-10-14_39500_140", "ref-b"), feed("eb_SE00_2026-10-14_39500_2", "ref-a")) is True

  def test_still_calls_a_page_the_bank_served_twice_a_copy_same_day_same_bank_id(self) -> None:
    assert ids_prove_distinct_bookings(feed("eb_SE00_2026-10-14_39500_7", "ref-a"), feed("eb_SE00_2026-10-14_39500_2", " ref-a ")) is False

  def test_proves_nothing_for_two_rows_under_one_bank_id_whatever_their_dates(self) -> None:
    # A re-dated entry (crm#2024).
    a = feed("eb_SE00_2026-11-15_-125000_0", "pay-1", import_source="open_payments")
    assert ids_prove_distinct_bookings(a, feed("eb_SE00_2026-11-16_-125000_0", " pay-1", import_source="open_payments")) is False
    assert ids_prove_distinct_bookings(a, feed("eb_SE00_2026-11-16_-125000_0", "pay-2", import_source="open_payments")) is True

  def test_proves_nothing_for_same_day_rows_of_one_amount_without_two_bank_ids(self) -> None:
    assert ids_prove_distinct_bookings(feed("eb_SE00_2026-10-14_39500_1", "ref-a"), feed("eb_SE00_2026-10-14_39500_0")) is False
    assert ids_prove_distinct_bookings(feed("eb_SE00_2026-10-14_39500_1", ""), feed("eb_SE00_2026-10-14_39500_0", "ref-a")) is False

  @pytest.mark.parametrize(
    "other",
    [
      feed("eb_SE00_2026-10-14_39500_0", bank_connection_id="bc-2"),
      feed("eb_SE99_2026-10-14_39500_0"),
      # Enable Banking and Open Payments share the 'eb' namespace: one account seen through two feeds.
      feed("eb_SE00_2026-10-14_39500_0", import_source="open_payments"),
      # The pre-June-2026 scheme keyed on the bank's id.
      feed("eb_acct-uid_8c2f0d"),
    ],
    ids=["reconnect", "another-account-scope", "another-feed", "old-id-format"],
  )
  def test_proves_nothing_across_a_reconnect_another_account_scope_another_feed_or_an_old_id_format(self, other: dict[str, Any]) -> None:
    assert ids_prove_distinct_bookings(feed("eb_SE00_2026-10-15_39500_0"), other) is False

  def test_proves_two_rows_of_one_uploaded_bank_file_distinct_never_two_uploads(self) -> None:
    def file(external_id: str, bank_file_import_id: str | None) -> dict[str, Any]:
      return {"external_id": external_id, "import_source": "csv_nordea_business", "bank_connection_id": None, "bank_file_import_id": bank_file_import_id}

    assert ids_prove_distinct_bookings(file("nordea_aaaa", "bfi-1"), file("nordea_bbbb", "bfi-1")) is True
    assert ids_prove_distinct_bookings(file("nordea_aaaa", "bfi-1"), file("nordea_bbbb", "bfi-2")) is False
    assert ids_prove_distinct_bookings(file("nordea_aaaa", "bfi-1"), file("nordea_bbbb", None)) is False
    assert ids_prove_distinct_bookings(file("nordea_aaaa", "bfi-1"), file("nordea_aaaa", "bfi-1")) is False


class TestBankFeedIbanOf:
  """crm#1498."""

  def test_reads_the_iban_scope_back_from_an_id_build_stable_external_ids_built(self) -> None:
    rows = [{"date": "2026-10-01", "amount": -399}, {"date": "2026-10-12", "amount": 266.15}]
    for external_id in build_stable_external_ids("eb", "SE4550000000058398257466", rows):
      assert bank_feed_iban_of(external_id) == "SE4550000000058398257466"

  def test_answers_none_when_the_origin_is_unknown(self) -> None:
    # A provider-uid scope (account without an IBAN).
    (uid_scoped,) = build_stable_external_ids("eb", "484e1c7e-0b5f-4b47-ade4-4a868eefaf7d", [{"date": "2026-10-01", "amount": 1}])
    for external_id in (uid_scoped, "seb_2026-10-01_-39900_0", "lansforsakringar_abc", None):
      assert bank_feed_iban_of(external_id) is None
