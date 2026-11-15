"""Prompts: ready-made conversations the user can start from Claude's prompt menu."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class PromptSpec:
  fn: Callable[..., Any]
  name: str
  title: str
  description: str


PROMPTS: list[PromptSpec] = []
