"""Port of src/lib/reports/__tests__/public-doc-templates.test.ts: the downloadable templates of Hjälp > Dokument & Mallar restate menu
paths of the app, and nothing else ties the two together."""

import json
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest

_WEB = next(parent for parent in Path(__file__).parents if (parent / "apps" / "web").is_dir()) / "apps" / "web"
_TEMPLATES = {path.name: path.read_text() for path in sorted((_WEB / "public" / "docs").glob("*.md"))}


def _strings(value: Any) -> Iterable[str]:
  if isinstance(value, str):
    yield value
  elif isinstance(value, dict):
    for child in value.values():
      yield from _strings(child)


def test_finds_the_templates() -> None:
  assert {"arkivplan-mall.md", "systemdokumentation-mall.md"} <= set(_TEMPLATES)


@pytest.mark.parametrize("name", _TEMPLATES)
def test_names_only_menu_labels_that_exist(name: str) -> None:
  labels = set(_strings(json.loads((_WEB / "src" / "messages" / "sv.json").read_text())))
  paths = re.findall(r"\*\*([^*]+ > [^*]+)\*\*", _TEMPLATES[name])
  assert [segment for path in paths for segment in path.split(" > ") if segment not in labels] == []


@pytest.mark.parametrize("name", _TEMPLATES)
def test_cites_no_internal_pr_or_issue_numbers(name: str) -> None:
  """Customer documents: detailed behandlingsregler belong in the generated systemdokumentation."""
  assert re.search(r"(?:\bPR|ärende|issue)\s*#\d+|#\d{3,}", _TEMPLATES[name], re.IGNORECASE) is None
