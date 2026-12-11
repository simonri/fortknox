"""Port of src/lib/modules/__tests__/manifest.test.ts at the f55bc8614 pin (18 cases, 18 ported).

The manifest is a contract: ids are public, every src/lib folder has an owner (or is declared infrastructure), and the
dependency graph is a DAG. A new folder, a typo'd claim or a cycle fails here, before anything resolves through it.

`lib_folders` name Accounted's src/lib folders (the ownership record), so the two cases that read the TS tree read
accounted_src_lib_dirs.json instead: every directory one and two levels under the pinned tree's src/lib, without
__tests__. Regenerate it at a re-pin from the pinned tree's src/lib (then `biome check --write` it):

  python3 -c "import json,os; d=sorted(p for p in (os.path.relpath(os.path.join(r,x),'.') for r,ds,_ in os.walk('.')
  for x in ds) if p.count('/')<2 and '__tests__' not in p); print(json.dumps({'pin':'<pin>','src_lib_dirs':d},indent=1))"
"""

import dataclasses
import json
import re
from collections.abc import Callable, Iterable
from pathlib import Path

import pytest
from api.companies.entitlement_keys import CAPABILITY
from api.companies.modules.manifest import INFRA_LIB_FOLDERS, MODULE_IDS, MODULE_LAYERS, MODULES, ModuleDefinition
from api.companies.modules.resolve import effective_dependencies, importable_modules, modules_in_dependency_order

_FIXTURE = json.loads(Path(__file__).with_name("accounted_src_lib_dirs.json").read_text())
SRC_LIB_DIRS: frozenset[str] = frozenset(_FIXTURE["src_lib_dirs"])

_DASHES = re.compile("[–—]")


def by_id(module_id: str) -> ModuleDefinition | None:
  return next((m for m in MODULES if m.id == module_id), None)


def claimants(pick: Callable[[ModuleDefinition], Iterable[str]], normalize: Callable[[str], str] = lambda s: s) -> dict[str, list[str]]:
  """Every claim string in one namespace, mapped to the modules that claim it."""
  owners: dict[str, list[str]] = {}
  for m in MODULES:
    for claim in pick(m):
      owners.setdefault(normalize(claim), []).append(m.id)
  return owners


def duplicates(owners: dict[str, list[str]]) -> list[str]:
  return [f"{claim}: {', '.join(ids)}" for claim, ids in owners.items() if len(ids) > 1]


class TestModuleManifest:
  def test_declares_every_id_in_module_ids_exactly_once_in_the_same_order(self) -> None:
    assert [m.id for m in MODULES] == list(MODULE_IDS)

  def test_uses_stable_kebab_case_ids_and_complete_dash_free_english_and_swedish_copy(self) -> None:
    for m in MODULES:
      assert re.fullmatch(r"[a-z][a-z0-9]*(-[a-z0-9]+)*", m.id), m.id
      assert m.name.strip() != "", f"{m.id}: name"
      assert m.name_sv.strip() != "", f"{m.id}: nameSv"
      # One sentence for the API docs.
      assert re.fullmatch(r"[A-Z][\s\S]*\.", m.summary), f"{m.id}: summary"
      assert not re.search(r"\.\s", m.summary[:-1]), f"{m.id}: summary is one sentence"
      for text in (m.name, m.name_sv, m.summary):
        assert not _DASHES.search(text), f"{m.id}: no em or en dashes"

  def test_has_at_least_one_kernel_and_kernels_come_first(self) -> None:
    kinds = [m.kind for m in MODULES]
    assert kinds[0] == "kernel"
    assert len(kinds) - 1 - kinds[::-1].index("kernel") < kinds.index("block")

  def test_names_only_real_capability_keys_and_two_letter_jurisdiction_codes(self) -> None:
    keys = {v for k, v in vars(type(CAPABILITY)).items() if not k.startswith("_")}
    for m in MODULES:
      if m.capability is not None:
        assert m.capability in keys, f"{m.id}: {m.capability}"
      for code in m.jurisdictions:
        assert re.fullmatch(r"[A-Z]{2}", code), m.id

  def test_is_frozen_all_the_way_down(self) -> None:
    assert isinstance(MODULES, tuple)
    assert isinstance(INFRA_LIB_FOLDERS, tuple)
    for m in MODULES:
      with pytest.raises(dataclasses.FrozenInstanceError):
        m.name = "changed"  # type: ignore[misc]
      for values in (m.depends_on, m.uses, m.lib_folders, m.operation_prefixes, m.v1_segments, m.jurisdictions):
        assert isinstance(values, tuple), m.id


class TestDependencies:
  ids = frozenset(MODULE_IDS)

  def test_reference_existing_modules_never_the_module_itself(self) -> None:
    for m in MODULES:
      for dep in m.depends_on:
        assert dep in self.ids, f"{m.id} -> {dep}"
        assert dep != m.id, f"{m.id} depends on itself"

  def test_never_let_a_kernel_depend_on_a_block_and_leave_the_implicit_kernel_out_of_a_block(self) -> None:
    for m in MODULES:
      for dep in m.depends_on:
        target = by_id(dep)
        if m.kind == "kernel":
          assert target is not None and target.kind == "kernel", f"kernel {m.id} -> {dep}"
        else:
          assert target is not None and target.kind == "block", f"block {m.id} lists kernel {dep}: it is implicit"

  def test_form_an_acyclic_graph_whose_dependency_order_puts_every_dependency_first(self) -> None:
    order = [m.id for m in modules_in_dependency_order()]
    assert sorted(order) == sorted(MODULE_IDS)
    for m in MODULES:
      for dep in effective_dependencies(m):
        assert order.index(dep) < order.index(m.id), f"{dep} before {m.id}"


class TestLayersAndCodeDependencies:
  ids = frozenset(MODULE_IDS)

  @staticmethod
  def rank(module_id: str) -> int:
    module = by_id(module_id)
    assert module is not None
    return MODULE_LAYERS.index(module.layer)

  def test_put_every_module_in_a_known_layer_and_the_kernel_layer_holds_exactly_the_kernels(self) -> None:
    for m in MODULES:
      assert m.layer in MODULE_LAYERS, f"{m.id}: {m.layer}"
      assert (m.layer == "kernel") == (m.kind == "kernel"), f"{m.id}: kind {m.kind}, layer {m.layer}"

  def test_name_existing_blocks_in_uses_never_the_module_itself_or_a_depends_on_entry_again_and_none_for_a_kernel(self) -> None:
    for m in MODULES:
      if m.kind == "kernel":
        assert m.uses == (), f"kernel {m.id} uses a block"
      assert len(set(m.uses)) == len(m.uses), f"{m.id}: uses lists a module twice"
      for used in m.uses:
        assert used in self.ids, f"{m.id} uses {used}"
        assert used != m.id, f"{m.id} uses itself"
        assert used not in m.depends_on, f"{m.id}: {used} is already in dependsOn"
        target = by_id(used)
        assert target is not None and target.kind == "block", f"{m.id} uses kernel {used}: it is implicit"

  def test_never_point_depends_on_or_uses_at_a_higher_layer(self) -> None:
    for m in MODULES:
      for target in importable_modules(m):
        assert self.rank(target) <= self.rank(m.id), f"{m.id} ({m.layer}) -> {target}"

  def test_form_an_acyclic_graph_together(self) -> None:
    state: dict[str, str] = {}
    cycles: list[str] = []

    def visit(module_id: str, path: list[str]) -> None:
      state[module_id] = "open"
      module = by_id(module_id)
      assert module is not None
      for nxt in sorted(importable_modules(module)):
        if state.get(nxt) == "open":
          cycles.append(" -> ".join([*path, nxt]))
        elif nxt not in state:
          visit(nxt, [*path, nxt])
      state[module_id] = "done"

    for m in MODULES:
      if m.id not in state:
        visit(m.id, [m.id])
    assert cycles == []


class TestClaims:
  def test_claim_each_operation_prefix_at_most_once(self) -> None:
    assert duplicates(claimants(lambda m: m.operation_prefixes)) == []
    for m in MODULES:
      for prefix in m.operation_prefixes:
        assert re.fullmatch(r"[a-z][a-z0-9-]*", prefix), m.id

  def test_claim_each_v1_path_at_most_once(self) -> None:
    # Placeholder names do not make a claim distinct.
    def normalize(claim: str) -> str:
      return "/".join(":" if seg.startswith(":") else seg for seg in claim.split("/"))

    assert duplicates(claimants(lambda m: m.v1_segments, normalize)) == []
    for m in MODULES:
      for claim in m.v1_segments:
        assert re.fullmatch(r"[a-z][a-z0-9-]*(/(:[a-zA-Z]+|[a-z][a-z0-9-]*))*", claim), m.id

  def test_claim_each_src_lib_folder_at_most_once_and_never_one_declared_as_infrastructure(self) -> None:
    assert duplicates(claimants(lambda m: m.lib_folders)) == []
    infra = set(INFRA_LIB_FOLDERS)
    for m in MODULES:
      for folder in m.lib_folders:
        assert folder not in infra, f"{m.id} claims infra {folder}"
    assert len(set(INFRA_LIB_FOLDERS)) == len(INFRA_LIB_FOLDERS)

  def test_point_at_folders_that_exist(self) -> None:
    # A rename must move the claim along.
    for m in MODULES:
      for folder in m.lib_folders:
        assert folder in SRC_LIB_DIRS, f"{m.id}: src/lib/{folder}"
    for folder in INFRA_LIB_FOLDERS:
      assert folder in SRC_LIB_DIRS, f"infra: src/lib/{folder}"

  def test_give_every_top_level_src_lib_folder_exactly_one_owner_a_module_or_infra_lib_folders(self) -> None:
    folders = sorted(d for d in SRC_LIB_DIRS if "/" not in d)
    top_level_owners = claimants(lambda m: [f for f in m.lib_folders if "/" not in f])
    for folder in INFRA_LIB_FOLDERS:
      top_level_owners.setdefault(folder, []).append("infra")
    problems = [
      f"src/lib/{f} has no owner: add it to a module's libFolders or to INFRA_LIB_FOLDERS in lib/modules/manifest.ts"
      if not owners
      else f"src/lib/{f} is claimed by {' and '.join(owners)}"
      for f, owners in ((f, top_level_owners.get(f, [])) for f in folders)
      if len(owners) != 1
    ]
    assert problems == []

  def test_carve_sub_folders_only_out_of_a_folder_another_module_owns(self) -> None:
    top_level = {f: m.id for m in MODULES for f in m.lib_folders if "/" not in f}
    for m in MODULES:
      for folder in (x for x in m.lib_folders if "/" in x):
        parent = top_level.get(folder.split("/")[0])
        assert parent is not None, f"{m.id}: {folder} needs an owned parent folder"
        assert parent != m.id, f"{m.id}: {folder} is already its own parent's"
