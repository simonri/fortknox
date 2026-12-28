"""Port of src/lib/import/__tests__/sie-numbering-texts.test.ts: what the import screens say about voucher numbers, held
against what the importer does. The texts are in the web's message files and drifted from it once: crm#1599 made a skipped
voucher keep its number while the review step still said every voucher got a new one. Each claim stands next to the
behavior behind it, so that changing either fails here."""

import json
from pathlib import Path
from typing import Any

import pytest
from api.sie.append import select_sie_append_entries
from api.sie.parser import parse_sie_file
from api.sie.voucher_preparation import prepare_sie_vouchers
from api.tests.import_export.sie_files import identity, sie

MESSAGES = Path(__file__).parents[6] / "apps/web/src/messages"
ACCOUNTS = identity("1930", "3001")

# A Fortnox year where A2 was cancelled in the source: every row struck, nothing to book.
FILE = sie(
  "#FLAGGA 0",
  '#PROGRAM "Fortnox" "3.0"',
  "#SIETYP 4",
  "#RAR 0 20260101 20261231",
  '#VER A 1 20260304 "Faktura 1"',
  "{",
  "#TRANS 1930 {} 100.00",
  "#TRANS 3001 {} -100.00",
  "}",
  '#VER A 2 20260305 "Makulerad"',
  "{",
  "#BTRANS 1930 {} 200.00",
  "#BTRANS 3001 {} -200.00",
  "}",
  '#VER A 3 20260306 "Faktura 3"',
  "{",
  "#TRANS 1930 {} 300.00",
  "#TRANS 3001 {} -300.00",
  "}",
)


def said(locale: str, key: str) -> str:
  found: Any = json.loads((MESSAGES / f"{locale}.json").read_text())["import"]
  for part in key.split("."):
    found = found[part]
  return str(found)


def prepared(content: str = FILE) -> tuple[dict[str, Any], list[dict[str, Any]]]:
  parsed = parse_sie_file(content)
  return parsed, prepare_sie_vouchers(parsed, ACCOUNTS, "B", "import-1", start_ordinal=0, account_ids={})["preparedEntries"]


def test_an_import_keeps_a_skipped_vouchers_number_as_an_explained_gap() -> None:
  _, entries = prepared()
  assert [(entry["sourceId"], (entry.get("numberGap") or {"count": 0})["count"]) for entry in entries] == [("A1", 0), ("A3", 1)]
  assert "A2 (makulerat i källsystemet)" in entries[1]["numberGap"]["explanation"]
  assert "behåller sitt nummer som en förklarad lucka" in said("sv", "sie_review.what_vouchers")
  assert "keeps its number as an explained gap" in said("en", "sie_review.what_vouchers")


def test_the_text_says_that_an_append_holds_no_numbers() -> None:
  assert "behåller inte sitt nummer" in said("sv", "sie_review.what_vouchers")
  assert "does not keep its number" in said("en", "sie_review.what_vouchers")


@pytest.mark.needs_stub("api.sie.append.select_sie_append_entries")
def test_an_append_holds_no_numbers() -> None:
  parsed, entries = prepared()
  verdicts = {entry["sourceOrdinal"]: {"sourceOrdinal": entry["sourceOrdinal"], "verdict": "new", "entryId": None, "voucher": None} for entry in entries}
  appended = select_sie_append_entries(entries, verdicts, lambda ordinal: parsed["vouchers"][ordinal], ACCOUNTS, {})
  assert [(entry["sourceId"], entry.get("numberGap")) for entry in appended.entries] == [("A1", None), ("A3", None)]


def test_no_text_promises_new_numbers_and_the_underlag_step_dates_the_old_behavior() -> None:
  assert "nya verifikationsnummer" not in said("sv", "sie_review.what_vouchers").lower()
  assert "new voucher number" not in said("en", "sie_review.what_vouchers").lower()
  assert "numrerar om" not in said("sv", "underlag_renumbered_hint").lower()
  assert "renumbers" not in said("en", "underlag_renumbered_hint").lower()
  assert "senast 2 november 2026" in said("sv", "underlag_renumbered_hint")
  assert "on or before 2 November 2026" in said("en", "underlag_renumbered_hint")


def test_the_chosen_series_is_only_for_a_voucher_without_one() -> None:
  _, entries = prepared(sie(FILE, '#VER "" 4 20260307 "Utan serie"', "{", "#TRANS 1930 {} 400.00", "#TRANS 3001 {} -400.00", "}"))
  assert [entry["series"] for entry in entries] == ["A", "A", "B"]
  swedish, english = said("sv", "sie_review.voucher_series_hint"), said("en", "sie_review.voucher_series_hint")
  assert "bara för verifikationer som saknar serie i filen" in swedish
  assert "behåller den" in swedish
  assert "only to vouchers without a series in the file" in english
  assert "keep it" in english
