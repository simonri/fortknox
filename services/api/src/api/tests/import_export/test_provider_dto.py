"""provider_dto.nested, the one reading of an object a provider payload nests under a key."""

from typing import Any

import pytest
from api.migration_providers.provider_dto import nested


def test_reads_the_nested_object() -> None:
  assert nested({"ref": {"id": "x"}}, "ref") == {"id": "x"}


@pytest.mark.parametrize("raw", [{}, *({"ref": value} for value in (None, "", "abc", 0, 5, True, [], [{"id": "x"}]))])
def test_is_empty_for_anything_else(raw: dict[str, Any]) -> None:
  assert nested(raw, "ref") == {}
