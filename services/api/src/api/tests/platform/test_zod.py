"""api.common.zod's JS regex semantics and issue mapping (no Accounted test file: the expected matches are what Node
answers for the same regex literal, e.g. `node -e 'console.log(/^\\s$/.test("\\u00a0"))'`)."""

from typing import Annotated

import pytest
from api.common.zod import ZodModel, ZString, regex, safe_parse, uuid
from api.common.zod import email as email_format


def matches(pattern: str, value: str) -> bool:
  class M(ZodModel):
    v: Annotated[ZString, regex(pattern)]

  return safe_parse(M, {"v": value}).success


class TestJsRegex:
  @pytest.mark.parametrize(
    ("pattern", "value", "expected"),
    [
      # $ is the end of input: Python's $ would also match before a trailing newline.
      (r"^\d{4}-\d{2}-\d{2}$", "2025-03-15", True),
      (r"^\d{4}-\d{2}-\d{2}$", "2025-03-15\n", False),
      # \d is ASCII without the u flag.
      (r"^\d{4}-\d{2}-\d{2}$", "２０２５-03-15", False),
      # \s is Unicode White_Space plus BOM, with or without the u flag.
      (r"^\s$", " ", True),
      (r"^\s$", " ", True),
      (r"^\s$", "﻿", True),
      (r"^\s$", " ", True),
      (r"^\s$", "\u0085", False),
      (r"^\S$", " ", False),
      (r"^[\s,]+$", " ,　", True),
      # . is anything but a line terminator.
      (r"^.$", "\r", False),
      (r"^.$", " ", False),
      (r"^.$", "\u0085", True),
      # Named groups.
      (r"^(?<year>\d{4})$", "2025", True),
    ],
  )
  def test_matches_as_the_js_literal_does(self, pattern: str, value: str, expected: bool) -> None:
    assert matches(pattern, value) is expected


class TestFormats:
  def test_uuid_refuses_a_trailing_newline(self) -> None:
    class M(ZodModel):
      id: Annotated[ZString, uuid()]

    assert safe_parse(M, {"id": "550e8400-e29b-41d4-a716-446655440000"}).success is True
    result = safe_parse(M, {"id": "550e8400-e29b-41d4-a716-446655440000\n"})
    assert result.success is False
    assert result.error is not None
    assert (result.error.issues[0].code, result.error.issues[0].message) == ("invalid_format", "Invalid UUID")

  def test_email_refuses_a_trailing_newline(self) -> None:
    class M(ZodModel):
      email: Annotated[ZString, email_format()]

    assert safe_parse(M, {"email": "bob@test.com"}).success is True
    assert safe_parse(M, {"email": "bob@test.com\n"}).success is False


class TestIssues:
  def test_maps_type_and_size_failures_onto_zod_codes(self) -> None:
    class M(ZodModel):
      name: ZString
      tags: list[ZString]

    result = safe_parse(M, {"tags": [1]})
    assert result.error is not None
    assert [(i.code, i.path, i.message) for i in result.error.issues] == [
      ("invalid_type", ["name"], "Invalid input: expected string, received undefined"),
      ("invalid_type", ["tags", 0], "Invalid input: expected string, received number"),
    ]
