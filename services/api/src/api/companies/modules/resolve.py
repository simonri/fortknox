"""Pure lookups over the module manifest (api.companies.modules.manifest): which module owns an operation id, a v1 path
or a src/lib file (port of src/lib/modules/resolve.ts, ported early by tenancy.api.06 for the capabilities resolver).
Each answers a module id or None."""

import re

from api.companies.modules.manifest import MODULES, ModuleDefinition, ModuleId

_BY_ID: dict[str, ModuleDefinition] = {m.id: m for m in MODULES}

_BY_OPERATION_PREFIX: dict[str, ModuleId] = {prefix: m.id for m in MODULES for prefix in m.operation_prefixes}

# v1 claims as segment lists, longest first so the most specific claim wins (a stable sort, as Array.prototype.sort is).
_V1_CLAIMS: list[tuple[list[str], ModuleId]] = sorted(((claim.split("/"), m.id) for m in MODULES for claim in m.v1_segments), key=lambda c: -len(c[0]))

# lib folder claims, longest first so `bokslut/assets` beats `bokslut`.
_LIB_CLAIMS: list[tuple[str, ModuleId]] = sorted(((folder, m.id) for m in MODULES for folder in m.lib_folders), key=lambda c: -len(c[0]))


def get_module(module_id: str) -> ModuleDefinition | None:
  return _BY_ID.get(module_id)


def require_module(module_id: ModuleId) -> ModuleDefinition:
  """A module the caller knows exists (the TS overload of getModule for a ModuleId)."""
  return _BY_ID[module_id]


def module_for_operation_id(operation_id: str) -> ModuleId | None:
  """The module of an operation id such as `invoices.book`: its prefix before the first dot."""
  dot = operation_id.find(".")
  if dot <= 0:
    return None
  return _BY_OPERATION_PREFIX.get(operation_id[:dot])


def _is_placeholder(segment: str) -> bool:
  return segment.startswith(":") or (segment.startswith("{") and segment.endswith("}"))


def module_for_v1_path(path: str) -> ModuleId | None:
  """The module of a v1 path: a registered pattern (`/api/v1/companies/:companyId/invoices/:id`), its OpenAPI spelling
  (`{companyId}`) or a concrete request path. None outside /api/v1 or for a segment no module claims."""
  clean = re.split(r"[?#]", path)[0]
  prefix = "/api/v1/"
  if not clean.startswith(prefix):
    return None
  segments = [s for s in clean[len(prefix) :].split("/") if s]
  # /api/v1/companies/{companyId}/<segment>/... is company-scoped; a bare /api/v1/companies is the company list,
  # claimed like any other segment.
  rest = segments[2:] if segments and segments[0] == "companies" and len(segments) >= 3 else segments
  if not rest:
    return None
  for claim, module in _V1_CLAIMS:
    if len(claim) > len(rest):
      continue
    if all(_is_placeholder(seg) or seg == rest[i] for i, seg in enumerate(claim)):
      return module
  return None


def _lib_relative(file_path: str) -> str | None:
  """The path relative to src/lib, without extension, for any of the spellings a caller has at hand: `src/lib/x/y.ts`,
  an absolute path containing `/src/lib/`, `@/lib/x/y`, `lib/x/y`, or a path already relative to src/lib. None for a
  path that is clearly outside src/lib."""
  p = file_path.replace("\\", "/")
  marker = p.find("/src/lib/")
  if marker >= 0:
    rel = p[marker + len("/src/lib/") :]
  elif p.startswith("src/lib/"):
    rel = p[len("src/lib/") :]
  elif p.startswith("@/lib/"):
    rel = p[len("@/lib/") :]
  elif p.startswith("lib/"):
    rel = p[len("lib/") :]
  elif p.startswith(("/", "@/", "src/", ".")):
    return None
  else:
    rel = p
  rel = re.sub(r"\.(d\.ts|tsx?|mjs|cjs|js)$", "", rel)
  rel = re.sub(r"/index$", "", rel)
  return rel or None


def module_for_lib_path(file_path: str) -> ModuleId | None:
  """The module that owns a file under src/lib, by the longest `lib_folders` claim. None for shared infrastructure
  (INFRA_LIB_FOLDERS, files directly in src/lib) and for paths outside src/lib."""
  rel = _lib_relative(file_path)
  if not rel:
    return None
  for folder, module in _LIB_CLAIMS:
    if rel == folder or rel.startswith(f"{folder}/"):
      return module
  return None


def effective_dependencies(module: ModuleDefinition) -> tuple[ModuleId, ...]:
  """A module's dependencies including the implicit ones: every block needs every kernel."""
  if module.kind == "kernel":
    return module.depends_on
  kernels = [m.id for m in MODULES if m.kind == "kernel"]
  return tuple(dict.fromkeys([*kernels, *module.depends_on]))


def importable_modules(module: ModuleDefinition) -> frozenset[ModuleId]:
  """The modules a module's code may import besides itself, the kernel and shared infrastructure: its product
  dependencies (`depends_on`) and its code dependencies (`uses`)."""
  return frozenset([*module.depends_on, *module.uses])


def modules_in_dependency_order() -> tuple[ModuleDefinition, ...]:
  """Every module with its dependencies before it (kernels first), stable in manifest order otherwise. Raises when
  `depends_on` forms a cycle or names an unknown module."""
  ordered: list[ModuleDefinition] = []
  placed: set[str] = set()
  remaining = list(MODULES)
  while remaining:
    index = next((i for i, m in enumerate(remaining) if all(dep in placed for dep in effective_dependencies(m))), -1)
    if index < 0:
      raise ValueError(f"module dependsOn is cyclic or names an unknown module: {', '.join(m.id for m in remaining)}")
    nxt = remaining.pop(index)
    ordered.append(nxt)
    placed.add(nxt.id)
  return tuple(ordered)
