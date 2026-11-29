"""The Accounted pin (docs/port/PIN): the commits the port is generated from, and the extracted trees holding them."""

from __future__ import annotations

from pathlib import Path

PIN_FILE = Path(__file__).resolve().parent.parent / "PIN"
CACHE = Path.home() / ".cache/fortknox"
# The clone that holds both commits, for `git diff` between them. Read only: never fetch, pull or check out in it.
GIT_SOURCE = CACHE / "accounted-src"


def read_pin() -> dict[str, str]:
  out = {}
  for line in PIN_FILE.read_text().splitlines():
    line = line.strip()
    if line and not line.startswith("#"):
      key, _, value = line.partition("=")
      out[key.strip()] = value.strip()
  return out


def tree(commit: str) -> Path:
  return CACHE / f"accounted-{commit}"


def head_tree() -> Path:
  return tree(read_pin()["head"])


def base_tree() -> Path:
  return tree(read_pin()["base"])
