"""Port cases: the documents routes and crons parse numbers and file names with JS semantics (Node's parseInt and a
RegExp `$` without the m flag), not Python's Unicode `\\d`/`\\s` or its before-a-final-newline `$`."""

import pytest
from api.documents import endpoints, jobs
from api.documents.js_number import js_parse_int
from api.settings import settings


class TestJsParseInt:
  @pytest.mark.parametrize(
    ("raw", "expected"),
    [
      ("50", 50),
      ("  12abc", 12),
      ("-3", -3),
      ("+7", 7),
      ("abc", None),
      ("", None),
      # Node: parseInt('٣', 10) is NaN (Arabic-Indic digit), parseInt('\x1c5', 10) is NaN (U+001C is no JS space),
      # parseInt('﻿7', 10) is 7 (U+FEFF is JS whitespace), parseInt(' 5', 10) is 5 (line separator).
      ("٣", None),
      ("\x1c5", None),
      ("\x855", None),
      ("﻿7", 7),
      (" 5", 5),
    ],
  )
  def test_reads_what_node_parseint_reads(self, raw: str, expected: int | None) -> None:
    assert js_parse_int(raw) == expected

  def test_verify_batch_size_falls_back_to_200_where_node_gives_nan(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "DOCUMENT_VERIFY_BATCH_SIZE", "٣")
    assert jobs.verify_batch_size() == 200
    monkeypatch.setattr(settings, "DOCUMENT_VERIFY_BATCH_SIZE", "﻿7")
    assert jobs.verify_batch_size() == 7
    monkeypatch.setattr(settings, "DOCUMENT_VERIFY_BATCH_SIZE", "0")
    assert jobs.verify_batch_size() == 200


class TestFileNameSuffixes:
  def test_heic_suffix_matches_only_at_the_end_of_input(self) -> None:
    assert endpoints._HEIC_SUFFIX.sub("", "IMG.HEIC", count=1) == "IMG"
    assert endpoints._HEIC_SUFFIX.sub("", "IMG.heif", count=1) == "IMG"
    # 'x.HEIC\n'.replace(/\.hei[cf]$/i, '') leaves the name as it is in JS.
    assert endpoints._HEIC_SUFFIX.sub("", "x.HEIC\n", count=1) == "x.HEIC\n"

  def test_stem_matches_only_at_the_end_of_input(self) -> None:
    assert endpoints._STEM.sub("", "kvitto.pdf", count=1) == "kvitto"
    assert endpoints._STEM.sub("", "a.b.png", count=1) == "a.b"
    # 'x.png\n'.replace(/\.[^.]+$/, ''): [^.]+ takes 'png\n' up to the end of input.
    assert endpoints._STEM.sub("", "x.png\n", count=1) == "x"
