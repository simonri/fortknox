"""Port of src/lib/agent/tools/__tests__/registry.test.ts."""

import asyncio
from collections.abc import Sequence

import pytest
from api.agent.tools.registry import AgentToolRegistry
from api.agent.tools.types import AgentTool, is_staged_operation
from api.tests.agent.conftest import Calls


def tool(name: str) -> AgentTool:
  return AgentTool(name=name, description=f"desc {name}", input_schema={"type": "object", "properties": {}}, execute=Calls())


@pytest.fixture
def registry() -> AgentToolRegistry:
  return AgentToolRegistry()


class Loader:
  """Answers each load with the next of `results`, after the other lookups have had their turn."""

  def __init__(self, *results: list[AgentTool] | Exception) -> None:
    self.results = list(results)
    self.calls = 0

  async def __call__(self) -> Sequence[AgentTool]:
    self.calls += 1
    await asyncio.sleep(0)
    result = self.results.pop(0)
    if isinstance(result, Exception):
      raise result
    return result


@pytest.mark.asyncio
class TestLoaders:
  async def test_does_not_run_a_loader_until_a_tool_is_looked_up(self, registry: AgentToolRegistry) -> None:
    loader = Loader([tool("a")])
    registry.register_loader(loader)
    assert loader.calls == 0
    found = await registry.get("a")
    assert found is not None and found.name == "a"
    assert loader.calls == 1

  async def test_runs_the_loader_once_for_concurrent_and_later_lookups(self, registry: AgentToolRegistry) -> None:
    loader = Loader([tool("a"), tool("b")])
    registry.register_loader(loader)
    one, many = await asyncio.gather(registry.get("a"), registry.get_many(["b", "missing", "a"]))
    assert one is not None and one.name == "a"
    assert [t.name for t in many] == ["b", "a"]
    await registry.get_many(["a"])
    assert loader.calls == 1

  async def test_does_not_cache_a_failed_load(self, registry: AgentToolRegistry) -> None:
    loader = Loader(RuntimeError("chunk load failed"), [tool("a")])
    registry.register_loader(loader)
    first, second = await asyncio.gather(registry.get("a"), registry.get("a"), return_exceptions=True)
    assert isinstance(first, RuntimeError) and isinstance(second, RuntimeError)
    assert loader.calls == 1
    found = await registry.get("a")
    assert found is not None and found.name == "a"
    assert loader.calls == 2

  async def test_answers_with_no_tools_when_nothing_is_registered(self, registry: AgentToolRegistry) -> None:
    assert await registry.get("a") is None
    assert await registry.get_many(["a"]) == []


def test_a_door_resolver_that_raises_leaves_the_tool_unclassified(registry: AgentToolRegistry) -> None:
  assert registry.door_of(tool("a")) is None
  registry.register_door_resolver(Calls(RuntimeError("no door")).sync)
  assert registry.door_of(tool("a")) is None


def test_recognises_a_staged_operation_by_its_envelope() -> None:
  assert is_staged_operation({"staged": True, "risk_level": "low"})
  assert not is_staged_operation({"staged": True})
  assert not is_staged_operation({"staged": "true", "risk_level": "low"})
  assert not is_staged_operation(None)
