"""What the composition tests share: the import scan (lib/modules/__tests__/import-scan.ts's scanLibImports, for one
module) and a frozen check."""

import ast
import dataclasses
import functools
import importlib
import inspect
from collections.abc import Callable
from pathlib import Path
from typing import Any


def api_imports(module_name: str) -> set[str]:
  """The api.* modules a module imports at its top level. `from api.x import y` counts as api.x.y when y is a module
  (the leaf it reaches), else as api.x."""
  source = inspect.getsource(importlib.import_module(module_name))
  found: set[str] = set()
  for node in ast.parse(source).body:
    if isinstance(node, ast.Import):
      found.update(alias.name for alias in node.names if alias.name.startswith("api."))
    elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("api."):
      package = importlib.import_module(node.module)
      for alias in node.names:
        target = getattr(package, alias.name, None)
        found.add(f"{node.module}.{alias.name}" if inspect.ismodule(target) else node.module)
  return found


_API_ROOT = Path(importlib.import_module("api").__file__ or "").parent


def _module_file(name: str) -> Path | None:
  base = _API_ROOT.parent.joinpath(*name.split("."))
  for candidate in (base.with_suffix(".py"), base / "__init__.py"):
    if candidate.exists():
      return candidate
  return None


def _resolve(module: str, name: str | None) -> list[str]:
  """What `from module import name` (or `import module`) executes: the module, its parent packages, and name when it is a
  submodule."""
  targets = [module] if name is None or _module_file(f"{module}.{name}") is None else [module, f"{module}.{name}"]
  parts = module.split(".")
  return [*(".".join(parts[:i]) for i in range(2, len(parts))), *targets]


@functools.cache
def _edges(module: str) -> tuple[str, ...]:
  path = _module_file(module)
  if path is None:
    return ()
  found: list[str] = []
  for node in ast.parse(path.read_text()).body:
    if isinstance(node, ast.Import):
      for alias in node.names:
        if alias.name.startswith("api."):
          found.extend(_resolve(alias.name, None))
    elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("api.") and node.level == 0:
      for alias in node.names:
        found.extend(_resolve(node.module, alias.name))
  return tuple(found)


def reaches(start: str, target: Callable[[str], bool]) -> list[str] | None:
  """The module-level import path from `start` to a module `target` accepts (lib/modules' cycle guards, over the api
  package's top-level imports: a function-level import runs only when called), or None."""
  parent: dict[str, str | None] = {start: None}
  queue = [start]
  while queue:
    node = queue.pop(0)
    if target(node):
      path = [node]
      step = parent[node]
      while step is not None:
        path.insert(0, step)
        step = parent[step]
      return path
    for nxt in _edges(node):
      if nxt not in parent:
        parent[nxt] = node
        queue.append(nxt)
  return None


def is_frozen(value: Any) -> bool:
  """Object.isFrozen: a frozen dataclass instance, or a tuple of them."""
  if isinstance(value, tuple):
    return all(is_frozen(item) for item in value)
  if dataclasses.is_dataclass(value) and not isinstance(value, type):
    return value.__dataclass_params__.frozen  # type: ignore[attr-defined]
  return False
