"""Re-record the test fixtures platform.knowledge.03 ports into services/api/src/api/tests/fixtures/.

  docs/port/tools/parity/setup.sh                                       # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_platform_test_fixtures.py   # writes the *.expected.json.gz files

| Fixture (under tests/parity/platform/)            | TS                                                    | Python (api.tests.fixtures)  |
| ------------------------------------------------- | ----------------------------------------------------- | ---------------------------- |
| test_fixture_strings.expected.json.gz             | platform_test_fixtures_oracle.ts#fixtureStrings       | camt053, mail_html           |
| camt053_many_entries.expected.json.gz             | tests/fixtures/camt053.ts#camt053ManyEntries          | camt053.camt053_many_entries |
| report_books.expected.json.gz                     | tests/fixtures/report-books.ts#reportBooks            | report_books.report_books    |
| streamed_xlsx.expected.json.gz                    | platform_test_fixtures_oracle.ts#streamedXlsxHex      | streamed_xlsx.streamed_xlsx  |
| handelsbanken_xlsx_rows.expected.json.gz          | platform_test_fixtures_oracle.ts#handelsbankenRows    | streamed_xlsx                |
| representative_companies.expected.json.gz         | platform_test_fixtures_oracle.ts#representativeCompanies | representative_companies  |
| full_raw_transaction.expected.json.gz             | platform_test_fixtures_oracle.ts#fullRawTransactionShape | full_raw_transaction      |
| engine_input_<export>.expected.json.gz            | tests/engine-input.ts                                 | engine_input                 |
| pg_fixture_constants.expected.json.gz             | platform_test_fixtures_oracle.ts#pgFixtureConstants   | bank_row_shapes, kontantmetod_carry |
"""

import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent))

from record_platform_mail import PLATFORM, record  # noqa: E402

ORACLE = "parity:platform_test_fixtures_oracle.ts"
U = {"$undefined": True}

HANDELSBANKEN = [
  ["Kontotransaktioner"],
  ["Kontonummer", "6789 123 456 789"],
  [],
  ["Reskontradatum", "Text", "Belopp", "Saldo"],
  [{"date": "2026-11-16"}, "KORTKÖP CLAS OHLSON", {"amount": -199.5}, {"amount": 10234.75}],
  [{"date": "2026-11-13", "format": "short"}, "Prel KORTKÖP ICA NÄRA", {"amount": -89}, {"amount": 10434.25}],
]
SHEETS: list[list[object]] = [
  [{"rows": HANDELSBANKEN}],
  [{"rows": HANDELSBANKEN}, {"descriptorSignature": False}],
  [{"rows": HANDELSBANKEN, "merges": ["A1:D1"], "trailingEmptyRows": 3}],
  [{"rows": [["a & b < c", "\"q\" 'x'", "", None, 12, 0, -0.5, 1e21, 0.1], ["a & b < c", {"amount": 0}, {"date": "1900-03-01"}]]}],
  [{"rows": [[None] * 27 + ["AB"]]}],
  [{"rows": []}],
  [{"rows": HANDELSBANKEN}, {"deflate": True}],
  [{"rows": HANDELSBANKEN, "merges": ["A1:B1", "A2:B2"]}, {"deflate": True, "descriptorSignature": False}],
]

LINK = {"id": "ev-1", "role": "produced", "onFailure": "fail"}
REVERSAL = {"id": "ev-2", "role": "reversal", "onFailure": "fail"}
CORRECTION = {"id": "ev-3", "role": "correction", "onFailure": "fail"}
RECORD_ARGS: list[list[object]] = [
  [{}],
  [{}, {"a": 1}],
  [{}, U, U],
  [{}, {"a": 1}, U, None, U],
  [{}, None],
  [{}, "<undefined>"],
  [{}, [1, 2], False, 0, ""],
]
CALLS: list[object] = [
  [0],
  [{"businessEvent": LINK}],
  [1, "<supabase>"],
  [2, "<supabase>", {"businessEvent": LINK}],
  [3, "<supabase>", {"x": 1}, {"businessEvent": LINK, "commitMethod": "manual"}],
  [4, "<supabase>", {"x": 1}, "<undefined>", {"businessEvent": LINK}],
  [3, "<supabase>", "<undefined>", {"businessEvents": {"reversal": REVERSAL, "correction": CORRECTION}}],
  [2, "<supabase>", {"businessEvents": {"correction": CORRECTION}}],
  [2, "<supabase>", {"businessEvents": {}}],
  [2, "<supabase>", {"businessEvent": None, "businessEvents": {"reversal": REVERSAL}}],
  [2, "<supabase>", {"other": 1}],
  [2, "<supabase>", [1]],
  [2, "<supabase>", None],
  [2, "<supabase>", {}],
]
KINDS: list[object] = ["ledger.storno", "ledger.correction", "ledger.posting", "", None, U, 1]


def main() -> None:
  with TemporaryDirectory() as tmp:
    t = Path(tmp)
    record(ORACLE, "fixtureStrings", [[]], PLATFORM / "test_fixture_strings.expected.json.gz", t)
    record("tests/fixtures/camt053.ts", "camt053ManyEntries", [[n] for n in (0, 1, 3, 29, 200)], PLATFORM / "camt053_many_entries.expected.json.gz", t)
    forms = ("aktiebolag", "enskild_firma", "ekonomisk_forening")
    record(
      "tests/fixtures/report-books.ts",
      "reportBooks",
      [[form] for form in forms] + [[form, {"priorYearVouchers": 3}] for form in forms],
      PLATFORM / "report_books.expected.json.gz",
      t,
    )
    record(ORACLE, "streamedXlsxHex", SHEETS, PLATFORM / "streamed_xlsx.expected.json.gz", t)
    record(ORACLE, "handelsbankenRows", [[]], PLATFORM / "handelsbanken_xlsx_rows.expected.json.gz", t)
    record(ORACLE, "representativeCompanies", [[]], PLATFORM / "representative_companies.expected.json.gz", t)
    record(ORACLE, "fullRawTransactionShape", [[]], PLATFORM / "full_raw_transaction.expected.json.gz", t)
    record("tests/engine-input.ts", "recordEngineCall", [[a] for a in RECORD_ARGS], PLATFORM / "engine_input_record.expected.json.gz", t)
    record("tests/engine-input.ts", "withoutEventLinks", [[c] for c in CALLS], PLATFORM / "engine_input_without_links.expected.json.gz", t)
    record("tests/engine-input.ts", "eventLinksOf", [[c] for c in CALLS], PLATFORM / "engine_input_links_of.expected.json.gz", t)
    record(
      "tests/engine-input.ts",
      "callsWithoutEventLinks",
      [[{"createJournalEntry": CALLS[:5], "reverseEntry": CALLS[5:]}], [{}]],
      PLATFORM / "engine_input_calls_without_links.expected.json.gz",
      t,
    )
    record("tests/engine-input.ts", "roleForKind", [[k] for k in KINDS], PLATFORM / "engine_input_role_for_kind.expected.json.gz", t)
    record(ORACLE, "pgFixtureConstants", [[]], PLATFORM / "pg_fixture_constants.expected.json.gz", t)


if __name__ == "__main__":
  main()
